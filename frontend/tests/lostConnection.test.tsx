import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import snapshot from '../../shared/fixtures/protocol/v2/state.snapshot.json';
import enrollment from '../../shared/nlp/application/v1/fixtures/enrollment-view.json';
import { App, returnPath } from '../src/App';
import { bridgeTransportStore } from '../src/store/transportStore';
import { useUserStore } from '../src/store/userStore';
import { findingsAccount as account, identity } from '../src/story-only/findingsFixtures';
import { analyticsUpdateFixture } from './analyticsFixture';
import { programFixture } from './programFixture';
import { thread } from './questionFixture';

/*
 * Whole pages while the program restarts or cannot be reached. What a page shows stays as it is, the header alone says
 * what is going on, and what was removed goes with the first state after the connection is back.
 */

const [alex] = snapshot.payload.conversations;
const robin = { ...alex, conversation_id: 'chat-2', platform_user_id: 'fan-2', display_name: 'Robin',
  latest_message: { ...alex.latest_message, message_id: 'message-2', text: 'Good evening' } };
let program: ReturnType<typeof programFixture>;
let binding: string;
let publication = identity;
let signedIn: boolean;
/** How long the program takes to answer a request. */
let slow: number;
let subjects: object[];
const requests: string[] = [];

const next = { ...identity, publication_revision: identity.publication_revision + 1, publication_id: '0123456789ab4def8123456789abcd00' };
const reference = { account_ref: identity.account_ref, conversation_ref: 'c1:' + 'a'.repeat(64), message_ref: 'm1:' + 'b'.repeat(64),
  source_revision: identity.source_revision, source_version_digest: 'sha256:' + 'c'.repeat(64), sent_at: '2026-09-19T10:00:00Z',
  span: { start: 0, end: 4 }, report_publication: identity.publication_id };
const ping = { subject_id: 1, label: 'Ping', occurrences: 1, messages: 1, first_seen: reference.sent_at, last_seen: reference.sent_at, earlier: null,
  mentions: [{ literal_key: 'Ping', sent_at: reference.sent_at, reference, next: { state: 'none_yet', reference: null } }] };
const model = { configured: true, selected: null, failure: null, resume_granularity: 'verified_files_and_rehashed_prefix',
  acquisitions: [], available_profiles: [], profiles: [] };
/** What the program answers now. A path that is not here is not found. */
const answers: Record<string, (url: URL, init?: RequestInit) => object> = {
  '/api/v1/companion/pins': () => ({ pins: [] }),
  '/api/v1/insights/full': () => analyticsUpdateFixture(),
  '/api/v1/insights/findings/publication': () => ({ schema_version: 'analytics-findings-readiness.v1', publication, availability: 'available',
    unavailable_reason: null, processing_mode: 'enabled', coverage: [{ task: 'message_topics', availability: 'current', eligible_messages: 1,
      complete_messages: 1, partial_messages: 0, pending_messages: 0, failed_messages: 0, unsupported_messages: 0, uncertain_messages: 0,
      scan_complete: true }] }),
  '/api/v1/insights/findings/conversation-subjects': () => ({ schema_version: 'analytics-conversation-subjects.v1',
    conversations: ['chat-1'], publication, expires_at: null, normalization_sha256: 'sha256:' + 'a'.repeat(64), availability: 'available',
    unavailable_reason: null, effective_window: { scope: 'effective', start: '2026-09-18T00:00:00Z', end: '2026-09-19T12:00:00Z' },
    reading: { complete: true, unread: 0, messages: null, paused: false }, row_page: { next_cursor: null, has_more: false,
      items: JSON.parse(JSON.stringify(subjects).replaceAll(identity.publication_id, publication.publication_id)) } }),
  '/api/v1/insights/questions/evidence': (_url, init) => ({ reference: JSON.parse(String(init?.body)), text: 'Ping me later', direction: 'inbound',
    checked_at: '2026-09-19T12:00:00Z', location: { conversation_id: 'chat-1', message_id: 'fixture' }, browser_span: reference.span }),
  '/api/v1/nlp/client-intents': () => ({ items: [], next_after: null }),
  '/api/v1/nlp/execution/view': () => ({ ...enrollment, current: { ...enrollment.current, creator_account_id: account } }),
  '/api/v1/nlp/license-reissue': () => ({ current: null }),
  '/api/v1/nlp/paid-insights': () => ({ schema_version: 'paid-insights-pilot.v1', profile_sha256: 'a'.repeat(64),
    can_process: true, can_preview: false, can_acquire_preview: false, can_purchase: false }),
  '/api/v1/nlp/previews/saved': () => ({ items: [], next_after: null }),
  '/api/v1/settings/creator-vault': () => ({ creator_account_id: account,
    policy: { enabled: false, policy_type: 'disabled', finite_horizon_days: null, revision: 0 },
    capabilities: { finite_retention: true, indefinite_retention: false, deletion_scopes: [], unlink_archive_treatments: [], export: true } }),
  '/api/v1/settings/history': () => ({ creator_account_id: account, settings_revision: 1, consent_policy_version: 'history-consent-v1',
    consent_revision: null, authorized_platform_creator_id: null, desired_state: 'not_started', effective_state: 'not_applied',
    effective_config_revision: null, recent_window_days: 30, page_size: 50, pages_per_wake: 2, request_interval_ms: 1000, retry_limit: 3,
    updated_at: '2026-09-19T12:00:00Z' }),
};

/** The messages of the page are up to date, for as long as the program says so. */
const current = () => ({
  get live_freshness() { return { ...snapshot.payload.live_freshness, expires_at: new Date(Date.now() + 120_000).toISOString() }; },
  catchup_freshness: { status: 'current', reason: null, gap_epoch: 1, uncertain_since: null, check_id: null,
    last_closed_at: '2026-09-19T12:00:00Z', observing_since: '2026-09-19T12:00:00Z', evaluated_at: '2026-09-19T12:00:00Z' },
});
function config() {
  document.getElementById('fastapi-config')?.remove();
  document.body.insertAdjacentHTML('beforeend', `<script id="fastapi-config" type="application/json">${JSON.stringify({
    FASTAPI_WS_URL: '/ws/bridge', BRIDGE_AUTH_TICKET: 'fixture', BRIDGE_ROLE: 'creator', CREATOR_ID: account, BRIDGE_BINDING: binding })}</script>`);
}
/** A run of the program, as it is once it is ready. */
function run(name: string) {
  binding = name;
  program = programFixture(account, name, { inbox: 'ready', findings: 'ready', analytics: 'ready', removals: 0 });
  program.conversations = [alex, robin];
  program.publications = { metrics: 'a', findings: 'a' };
  program.extension = true;
  program.listing = current();
  vi.stubGlobal('WebSocket', program.WebSocket);
}

beforeEach(() => {
  useUserStore.setState(useUserStore.getInitialState(), true);
  // The card of a fan stands beside the messages, as it does from the second visit on.
  localStorage.setItem('conversation-subjects-workspace-v1:' + account, 'true');
  vi.useFakeTimers();
  vi.setSystemTime('2026-09-19T14:00:00Z');
  requests.length = 0;
  publication = identity;
  signedIn = true;
  slow = 0;
  subjects = [ping];
  run('first');
  config();
  document.head.insertAdjacentHTML('beforeend', '<meta name="csrf-token" content="fixture">');
  vi.stubGlobal('fetch', vi.fn(async (input: string | URL, init?: RequestInit) => {
    const url = new URL(input, location.href);
    requests.push(url.pathname);
    if (!program.running) throw new TypeError('Failed to fetch');
    if (slow) await new Promise(done => setTimeout(done, slow));
    if (url.pathname === '/api/v1/startup/readiness') return new Response(null, { status: signedIn ? 204 : 401 });
    const conversation = /conversations\/([^/]+)\/messages$/.exec(url.pathname)?.[1];
    if (conversation) return Response.json({ ...thread(), creator_account_id: account, conversation_id: conversation, projection: snapshot.payload.projection,
      items: [{ ...thread().items[0], message_id: conversation, text: `Words of ${conversation}` }] });
    const answer = answers[url.pathname];
    return answer ? Response.json(answer(url, init)) : new Response(null, { status: 404 });
  }));
});
afterEach(() => {
  cleanup();
  program.stop();
  document.getElementById('fastapi-config')?.remove();
  document.querySelector('meta[name="csrf-token"]')?.remove();
  sessionStorage.clear();
  localStorage.clear();
  bridgeTransportStore.reset();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const advance = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));
/** What can be read, in the order of the page. Elements that only keep a place are hidden. */
function words(within = 'main') {
  const read = (node: Node): string => {
    if (!(node instanceof Element)) return getComputedStyle(node.parentElement!).visibility === 'hidden' ? '' : node.textContent ?? '';
    // jsdom takes milliseconds for the style of an element, so only those with a text of their own are asked.
    return node.tagName === 'SCRIPT' || !node.textContent ? '' : [...node.childNodes].map(read).join('');
  };
  return [...document.querySelectorAll(within)].map(read).join(' ');
}
const header = () => words('header');

async function visit(path: string, shown?: RegExp) {
  useUserStore.getState().actions.setUserRole('creator-ceo');
  window.history.replaceState(null, '', path);
  render(<App />);
  await act(() => vi.dynamicImportSettled());
  await advance(1000);
  if (!shown) return;
  act(() => program.progress('model', model));
  // The page computes digests, which takes real time.
  await vi.waitFor(async () => { await advance(100); expect(words()).toMatch(shown); }, 5000);
  await advance(5000);
}
/** The program cannot be reached for this time. */
async function away(ms: number, code?: number) {
  program.running = false;
  act(() => program.drop(code));
  await advance(ms);
}
/** The program can be reached again. The page connects by itself, after a delay that grew with its attempts. */
async function back() {
  program.running = true;
  const attempts = program.sockets.length;
  for (let waited = 0; waited < 40_000 && program.sockets.length === attempts; waited += 250) await advance(250);
  expect(program.sockets.length).toBeGreaterThan(attempts);
}
/** Every text that the page shows from now on, other than the one it has. */
function changes() {
  const main = document.querySelector('main')!;
  const before = main.textContent;
  const seen: (string | null)[] = [];
  new MutationObserver(() => { if (main.textContent !== before) seen.push(main.textContent); })
    .observe(main, { childList: true, subtree: true, characterData: true });
  return seen;
}

const PAGES: [path: string, shown: RegExp][] = [
  ['/', /Good evening/], ['/inbox?conversation=chat-1', /Words of chat-1.*Ping me later|Ping me later.*Words of chat-1/],
  ['/analytics', /Support/], ['/settings', /New messages are analyzed automatically/], ['/account', /unlocked/],
];

it.each<[path: string, shown: RegExp, prepare?: () => void]>([...PAGES,
  ['/inbox', /Waiting for messages/, () => {
    program.conversations = [];
    Object.assign(program.listing, { coverage: { ...snapshot.payload.coverage, status: 'unknown', phase: 'not_started', discovered_conversations: null } });
  }], ['/settings', /Not connected/, () => { program.extension = false; }],
])('leaves %s as it is while the program is away and when it is back: %s', async (path, shown, prepare) => {
  prepare?.();
  await visit(path, shown);
  const status = header();
  const read = words();
  const elements = [...document.querySelectorAll('main *')].filter(element => element.textContent);
  const seen = changes();
  await away(1000);
  expect(header()).toContain('Reconnecting…');
  expect(words()).toBe(read);
  await advance(15_000);
  expect(header()).toContain('Reconnecting…');
  expect(words()).toBe(read);
  // The results changed meanwhile, so the page reads them again.
  publication = next;
  program.publications = { metrics: 'b', findings: 'b' };
  requests.length = 0;
  slow = 1000;
  await back();
  for (const ms of [500, 1500, 5000]) {
    await advance(ms);
    expect(words()).toBe(read);
  }
  expect(seen).toEqual([]);
  expect(elements.filter(element => !element.isConnected)).toEqual([]);
  expect(header()).toBe(status);
  if (path === '/analytics') expect(requests).toEqual(expect.arrayContaining(['/api/v1/insights/full', '/api/v1/insights/findings/publication']));
  if (path.startsWith('/inbox?')) expect(requests).toContain('/api/v1/insights/findings/conversation-subjects');
});

it.each([
  ['/', true, /Hello/, /Good evening/], ['/', false, /Hello|Good evening|Robin/, /Dashboard/],
  ['/inbox?conversation=chat-1', true, /Hello|Words of chat-1|Ping me later/, /Good evening/],
  ['/inbox?conversation=chat-1', false, /Hello|Words of chat-1|Ping me later|Good evening/, /Inbox/],
  ['/analytics', true, /Support|on average/, /Summary/], ['/analytics', false, /Support|on average/, /Summary/],
])('takes away on %s what was removed meanwhile, with the first state, and with the conversation named: %s', async (path, named, gone, left) => {
  await visit(path, new RegExp(gone.source.split('|').map(word => `(?=.*${word})`).join('')));
  await away(20_000);
  for (const word of gone.source.split('|')) expect(words()).toContain(word);
  Object.assign(program.stores, { removals: 1, findings: 'starting', analytics: 'starting' }, named ? { removed: { 'chat-1': 1 } } : { removed_since: 1 });
  subjects = [];
  // The list and the reads take a while.
  slow = 5000;
  program.list = () => {};
  await back();
  expect(words()).not.toMatch(gone);
  expect(words()).toMatch(left);
  for (let waited = 0; waited < 10_000; waited += 1000) {
    await advance(1000);
    expect(words()).not.toMatch(gone);
  }
});

const everything = /Hello|Good evening|Alex|Robin|Words of|Ping|Support/;

it.each(PAGES.slice(0, 3))('shows nothing of the earlier account on %s after another one signed in while the page was away', async path => {
  await visit(path, everything);
  await away(20_000);
  expect(words()).toMatch(everything);
  program.stop();
  signedIn = false;
  slow = 5000;
  run('another');
  await back();
  // The page asks whether its own sign-in still holds, and shows nothing until it knows.
  expect(words('body')).not.toMatch(everything);
  await advance(6000);
  expect(words('body')).not.toMatch(everything);
  expect(screen.getByText('You were signed out.')).toBeTruthy();
});

it.each([['time runs', false], ['the computer sleeps', true]])('ends the sign-in at its time while the program is away and %s', async (_name, sleeps) => {
  program.remaining = 60;
  await visit('/inbox?conversation=chat-1', everything);
  await away(30_000);
  expect(words()).toMatch(everything);
  if (sleeps) {
    vi.setSystemTime(Date.now() + 8 * 60 * 60 * 1000);
    act(() => { window.dispatchEvent(new Event('focus')); });
  } else await advance(30_000);
  expect(words('body')).not.toMatch(everything);
  expect(screen.getByText('You were signed out.')).toBeTruthy();
});

it.each([['stopped', 1012], ['was lost', undefined]])('brings a person back to the same page and chat after a program that %s runs again', async (_name, code) => {
  const { virtualConsole } = jsdom;
  const loads = vi.fn();
  virtualConsole.on('jsdomError', loads);
  try {
    await visit('/inbox', /Words of chat-1/);
    fireEvent.click(screen.getByRole('button', { name: /Robin/ }));
    await vi.waitFor(async () => { await advance(100); expect(words()).toMatch(/Words of chat-2/); });
    // Only the chat of an address is taken along.
    window.history.replaceState(null, '', location.pathname + location.search + '&other=1');
    await away(20_000, code);
    program.stop();
    run('second');
    slow = 2000;
    await back();
    // The frame of the page stays, without a sign-in that isn't needed.
    expect(screen.getByRole('navigation')).toBeTruthy();
    expect(words()).toBe('Loading workspace');
    expect(screen.queryByText('You were signed out.')).toBeNull();
    expect(loads).not.toHaveBeenCalled();
    await advance(3000);
    expect(loads).toHaveBeenCalledOnce();
    expect(screen.queryByText('You were signed out.')).toBeNull();
  } finally {
    virtualConsole.off('jsdomError', loads);
  }
  // The browser loads the same address, and the program gives the page the binding of its run.
  cleanup();
  bridgeTransportStore.reset();
  config();
  slow = 0;
  await visit(returnPath(new URL(location.href)), /Words of chat-2/);
  expect(words()).not.toMatch(/Words of chat-1/);
});

it.each([['a phone', true], ['a wide window', false]])('shows the list on %s for an address whose chat is gone', async (_name, narrow) => {
  if (narrow) vi.stubGlobal('matchMedia', (query: string) => ({ matches: query.includes('max-width'), media: query,
    addEventListener: vi.fn(), removeEventListener: vi.fn(), addListener: vi.fn(), removeListener: vi.fn() }));
  await visit('/inbox?conversation=another-account', /Good evening/);
  expect(words()).toMatch(/Hello/);
  expect(words()).not.toMatch(/Words of|couldn’t|wrong|unavailable/i);
  expect(screen.queryByRole('alert')).toBeNull();
  if (!narrow) expect(words()).toMatch(/Select a conversation/);
  expect(requests).not.toContain('/api/v1/conversations/another-account/messages');
});

it('says that it connects while the first connection has no answer', async () => {
  program.running = false;
  await visit('/');
  expect(header()).toContain('Reconnecting…');
  expect(words()).toMatch(/Loading/);
  await back();
  await advance(1000);
  expect(words()).toMatch(/Good evening/);
  expect(header()).not.toContain('Reconnecting');
});
