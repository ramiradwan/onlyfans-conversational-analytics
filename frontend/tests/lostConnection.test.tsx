import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import snapshot from '../../shared/fixtures/protocol/v2/state.snapshot.json';
import enrollment from '../../shared/nlp/application/v1/fixtures/enrollment-view.json';
import type { FindingsCategoryFilter, FindingsDirection } from '../src/analytics/findingsContract';
import { App, returnPath } from '../src/App';
import { bridgeTransportStore } from '../src/store/transportStore';
import { useUserStore } from '../src/store/userStore';
import { findingsAccount as account, findingsRequest, groupedFindingsResponse, identity, findingsSource } from '../src/story-only/findingsFixtures';
import { literalsRequest, literalsResponse } from '../src/story-only/literalsFixtures';
import { analyticsUpdateFixture } from './analyticsFixture';
import { programFixture } from './programFixture';
import { answer as questionAnswer, catalog, thread } from './questionFixture';
import { reportFixture, reportRequest } from './recurringMentionsFixture';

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
let can_process: boolean;
const requests: string[] = [];

const next = { ...identity, publication_revision: identity.publication_revision + 1, publication_id: '0123456789ab4def8123456789abcd00' };
const reference = { account_ref: identity.account_ref, conversation_ref: 'c1:' + 'a'.repeat(64), message_ref: 'm1:' + 'b'.repeat(64),
  source_revision: identity.source_revision, source_version_digest: 'sha256:' + 'c'.repeat(64), sent_at: '2026-09-19T10:00:00Z',
  span: { start: 0, end: 4 }, report_publication: identity.publication_id };
const ping = { subject_id: 1, label: 'Ping', occurrences: 1, messages: 1, first_seen: reference.sent_at, last_seen: reference.sent_at, earlier: null,
  mentions: [{ literal_key: 'Ping', sent_at: reference.sent_at, reference, next: { state: 'none_yet', reference: null } }] };
const model = { configured: true, selected: null, failure: null, resume_granularity: 'verified_files_and_rehashed_prefix',
  acquisitions: [], available_profiles: [], profiles: [] };
/** What a request asks of the text analysis. */
function asked(params: URLSearchParams) {
  const task = params.get('category_task'), id = params.get('filter_category_id') ?? params.get('category_id');
  return { baseline: { ...publication, requested_window: { scope: 'requested' as const, start: params.get('start_date'), end: params.get('end_date') } },
    direction: params.get('direction') as FindingsDirection, evidence_limit: Number(params.get('evidence_limit')),
    category_filter: task && id ? { task: task as FindingsCategoryFilter['task'], category_id: id } : null };
}
/** What the program answers now. A path that is not here is not found. */
const answers: Record<string, (url: URL, init?: RequestInit) => object | Promise<object>> = {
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
  '/api/v1/insights/findings': ({ searchParams }) => groupedFindingsResponse({ ...findingsRequest, ...asked(searchParams), view: 'grouped' }),
  '/api/v1/insights/findings/literals': ({ searchParams }) => literalsResponse({ ...literalsRequest, ...asked(searchParams) }),
  '/api/v1/insights/findings/recurring-mentions': ({ searchParams }) => reportFixture({ ...reportRequest,
    subjectId: Number(searchParams.get('subject_id')) || null, limit: Number(searchParams.get('row_limit')),
    baseline: { ...reportRequest.baseline, ...publication } }),
  '/api/v1/insights/questions': (_url, init) => {
    if (init?.method !== 'POST') return catalog;
    const plan = JSON.parse(String(init.body));
    const reply = questionAnswer(plan);
    reply.question.cutoff = reply.question.plan.cutoff = reply.checked_at = plan.cutoff;
    return reply;
  },
  '/api/v1/insights/questions/evidence/context': (_url, init) => {
    const { reference } = JSON.parse(String(init?.body));
    if (reference.span?.start) return findingsSource(reference);
    return { ...findingsSource(reference, { text: 'Ping me later', browser_span: reference.span }),
      location: { conversation_id: 'chat-1', message_id: 'fixture' } };
  },
  '/api/v1/nlp/client-intents': () => ({ items: [], next_after: null }),
  '/api/v1/nlp/execution/view': () => ({ ...enrollment, current: { ...enrollment.current, creator_account_id: account } }),
  '/api/v1/nlp/license-reissue': () => ({ current: null }),
  '/api/v1/nlp/paid-insights': () => ({ schema_version: 'paid-insights-pilot.v1', profile_sha256: 'a'.repeat(64),
    can_process, can_preview: false, can_acquire_preview: false, can_purchase: false }),
  '/api/v1/nlp/previews/saved': () => ({ items: [], next_after: null }),
  '/api/v1/settings/creator-vault': () => ({ creator_account_id: account,
    policy: { enabled: false, policy_type: 'disabled', finite_horizon_days: null, shared: false, working_days: 90, oldest_message_at: null, revision: 0 },
    capabilities: { finite_retention: true, indefinite_retention: false, deletion_scopes: [], export: true } }),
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
    FASTAPI_WS_URL: '/ws/bridge', BRIDGE_AUTH_TICKET: 'fixture', BRIDGE_ROLE: 'creator', CREATOR_ID: account, BRIDGE_BINDING: binding, ACCOUNT_PASSKEY_ENABLED: true })}</script>`);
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
  can_process = true;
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
    return answer ? Response.json(await answer(url, init)) : new Response(null, { status: 404 });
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
  // jsdom takes milliseconds to work out the style of one element, so the page's rules say what they hide.
  const hides = [...document.styleSheets].flatMap(({ cssRules }) => [...cssRules] as CSSStyleRule[])
    .filter(rule => rule.style?.visibility === 'hidden').map(rule => rule.selectorText).concat('script', '[style*="visibility: hidden"]').join();
  const read = (node: Node): string => node instanceof Element
    ? node.matches(hides) ? '' : [...node.childNodes].map(read).join('') : node.textContent ?? '';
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
async function reconnect() {
  program.running = true;
  // A socket can be created on the last tick of advance(), before the program's first answer.
  program.answers = false;
  for (let waited = 0; waited < 40_000 && program.socket()?.readyState !== 0; waited += 250) await advance(250);
  expect(program.socket()?.readyState).toBe(0);
}
async function back() {
  await reconnect();
  act(() => program.answer());
  program.answers = true;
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
])('leaves everything but the extension’s status on %s as it is while the program is away and when it is back: %s', async (path, shown, prepare) => {
  prepare?.();
  await visit(path, shown);
  const status = header();
  const read = words();
  // Only the program knows whether the extension is connected.
  const live = { '/': 'Connected', '/settings': 'Not connected' }[path] ?? '';
  const kept = read.replace(live, '');
  const elements = [...document.querySelectorAll('main *')].filter(element => element.textContent);
  const seen = changes();
  await away(1000);
  expect(header()).toBe(status);
  expect(words()).toBe(kept);
  await advance(15_000);
  expect(header()).toMatch(/Updated |Some things couldn’t load/);
  expect(words()).toBe(kept);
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
  expect(new Set(seen).size).toBe(live ? 1 : 0);
  expect(elements.filter(element => !element.isConnected && element.textContent !== live)).toEqual([]);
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
    expect(words()).toBe('Loading…');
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

function phone() {
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: query.includes('max-width'), media: query,
    addEventListener: vi.fn(), removeEventListener: vi.fn(), addListener: vi.fn(), removeListener: vi.fn() }));
}
const sizes = [['a phone', true], ['a wide window', false]] as const;

it.each(sizes)('shows the list on %s for an address whose chat is gone', async (_name, narrow) => {
  if (narrow) phone();
  await visit('/inbox?conversation=another-account', /Good evening/);
  expect(words()).toMatch(/Hello/);
  expect(words()).not.toMatch(/Words of|couldn’t|wrong|unavailable/i);
  expect(screen.queryByRole('alert')).toBeNull();
  if (!narrow) {
    expect(screen.getByRole('heading', { name: 'Messages' })).toBeTruthy();
    expect(words().match(/Select a conversation/g)).toHaveLength(1);
    expect(words()).not.toMatch(/No conversation selected|Choose a conversation/);
  }
  expect(requests).not.toContain('/api/v1/conversations/another-account/messages');
});

it.each(sizes)('returns to the list on %s when the selected chat was removed while away', async (_name, narrow) => {
  if (narrow) phone();
  await visit('/inbox?conversation=chat-1', /Words of chat-1/);
  await away(20_000);
  program.conversations = [robin];
  Object.assign(program.stores, { removals: 1, removed: { 'chat-1': 1 } });
  await back();
  expect(words()).not.toMatch(/Hello|Words of|Alex|Ping/);
  expect(words()).toContain('Good evening');
  expect(screen.getByRole('button', { name: /Conversation with Robin/ })).toBeTruthy();
  expect(screen.getByRole('button', { name: /Unread\s*\(1\)/ })).toBeTruthy();
  expect(screen.queryByRole('button', { name: 'Back to conversations' })).toBeNull();
});

it('keeps the first connection quiet until the grace ends', async () => {
  program.running = false;
  await visit('/');
  expect(header()).not.toMatch(/Connecting|Some things couldn’t load/);
  await advance(3000);
  expect(header()).toContain('Some things couldn’t load');
  expect(document.querySelector('main[data-program-away]')).toBeTruthy();
  expect(document.querySelector('[data-phase]')).toBeNull();
  await back();
  await advance(1000);
  expect(words()).toMatch(/Good evening/);
  expect(header()).not.toContain('Connecting');
});

it('does not move the sign-in deadline later on a delayed reconnect', async () => {
  program.remaining = 60;
  const start = Date.now();
  await visit('/inbox?conversation=chat-1', everything);
  await away(20_000);
  await back();
  expect(words()).toMatch(everything);
  await advance(start + 60_000 - Date.now());
  expect(words('body')).not.toMatch(everything);
  expect(screen.getByText('You were signed out.')).toBeTruthy();
});

// Every control that remains usable works with what is already here.
const controls = 'a[href], button, input:not([aria-hidden=true]), select, textarea, [role=button], [role=combobox]';
function enabled(root: Element) {
  return [...root.querySelectorAll<HTMLElement>(controls)].filter(item =>
    !item.matches(':disabled, [aria-disabled=true]') && !item.closest('[hidden], [inert]'));
}
function nameOf(item: HTMLElement) {
  return (item.getAttribute('aria-label') || [...((item as HTMLInputElement).labels ?? [])].map(label => label.textContent).join(' ')
    || item.textContent || item.tagName).trim().replace(/\s+/g, ' ');
}
const settings = ['Browser extension', 'Message history', 'Full analytics', 'Text analysis', 'Stored messages'];
const sections = ['Optional text analysis options', 'Account text processing options', 'Show details'];
const list = ['Inbox details', 'All (2)', 'Conversation with Alex, 1 unread message', 'Hide what you’ve talked about'];
const questions = 'Conversation questions';
const recurring = 'What fans keep saying';
type Step = [control: string | RegExp, result: RegExp];
const ask: Step[] = [[questions, /Dates use/], ['Run question', /1 matching conversation/]];
const topics: Step[] = [['Topics', /Example topic/], ['Show phrases', /Quote 1/]];
const inbox = '/inbox?conversation=chat-1';
const analytics = '/analytics';
const subjectsShown = /Ping me later/;
it.each<[string, string, RegExp, Step[], string[], (() => void)?]>([
  ['Dashboard', '/', /Good evening/, [], ['Manage browser extension', 'Details', 'Open inbox', 'Alex', 'Robin']],
  ['Inbox', inbox, subjectsShown, [], [...list, 'New today, Ping, Raised once, Alex, Ping me later']],
  ['a subject', inbox, subjectsShown, [[/^New today, Ping/, /All subjects/]], [...list, 'All subjects']],
  ['Summary', analytics, /Support/, [], ['Summary', 'Chart', 'Table', 'Chart point']],
  ['questions', analytics, /Support/, ask, [questions]],
  ['a source', analytics, /Support/, [...ask, ['View source 1 for conversation 1', /Ping me later/]], ['Close']],
  ['Topics', analytics, /Support/, [...topics, [/^Example topic/, /Messages about/i]],
    ['Topics', 'How this is counted', 'See all topics', 'Report details']],
  ['a quote', analytics, /Support/, [...topics, [/^Quote 1/, /Open chat/]], ['Close']],
  ['a full report', analytics, /Support/, [[recurring, /processing options|Show details/]],
    [recurring, 'Show details', 'Full report processing options']],
  ['a saved report', analytics, /Support/, [[recurring, /Taylor/]],
    [recurring, 'Show details'], () => { can_process = false; }],
  ['Settings', '/settings', /New messages are analyzed automatically/, [], [...settings, ...sections]],
  ['Settings before pairing', '/settings', /Not connected/, [], [...settings, ...sections], () => { program.extension = false; }],
  ['Account', '/account', /unlocked/, [], []],
])('allows only local controls on %s after the connection is lost', async (_view, path, shown, steps, allowed, prepare) => {
  prepare?.();
  await visit(path, shown);
  const main = document.querySelector('main')!;
  for (const [label, result] of steps) {
    const target = enabled(main).find(item => typeof label === 'string' ? nameOf(item) === label : label.test(nameOf(item)));
    expect(target, String(label)).toBeTruthy();
    fireEvent.click(target!);
    await vi.waitFor(async () => { await advance(100); expect(document.body.textContent).toMatch(result); });
    await advance(1000);
  }
  await away(20_000);
  const dialog = document.querySelector('[role=dialog][aria-labelledby]');
  if (!dialog) {
    const shell = enabled(document.body).filter(item => !main.contains(item)).map(item =>
      nameOf(item).replace(/^Color mode:.*/, 'Color mode').replace(/^Status: (Updated |Some things couldn’t load).*/, 'Status'));
    expect(new Set(shell)).toEqual(new Set(['Open navigation', 'Status', 'Color mode', 'Dashboard', 'Inbox', 'Analytics', 'Settings', 'Account']));
  }
  const names = enabled(dialog ?? main).map(item => {
    const name = nameOf(item);
    if (name.startsWith('AAlexHello')) return 'Alex';
    if (name.startsWith('RRobinGood evening')) return 'Robin';
    return name.includes(': Positive tone,') ? 'Chart point' : name;
  });
  expect(new Set(names)).toEqual(new Set(allowed));
  if (_view === 'Dashboard') {
    fireEvent.click(screen.getAllByRole('button', { name: /Status: (Updated |Some things couldn’t load)/ })[0]);
    expect(enabled(screen.getByRole('dialog', { name: 'Status details' })).map(nameOf)).toEqual(['Copy details']);
  }
  if (_view === 'Topics') {
    const before = words();
    const direction = main.querySelector('[role=radio][aria-checked=true]')!;
    fireEvent.keyDown(direction, { key: 'ArrowRight' });
    fireEvent.keyDown(screen.getByRole('tab', { name: 'Topics' }), { key: 'ArrowLeft' });
    act(() => {
      window.history.replaceState(null, '', '#recurring-report');
      window.dispatchEvent(new HashChangeEvent('hashchange'));
    });
    await advance(500);
    expect(words()).toBe(before);
  }
  if (_view === 'Inbox') {
    const before = words();
    fireEvent.click(screen.getByRole('button', { name: 'Hide what you’ve talked about' }));
    fireEvent.click(screen.getByRole('button', { name: 'What you’ve talked about' }));
    expect(words()).toBe(before);
    fireEvent.click(screen.getByRole('button', { name: /New today, Ping/ }));
    await advance(500);
    expect(words()).toMatch(subjectsShown);
    fireEvent.click(screen.getByRole('button', { name: 'All subjects' }));
    expect(words()).toBe(before);
  }
  if (dialog) {
    const before = words();
    fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    await advance(500);
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(words()).toBe(before);
  }
});

it.each(['validation_failed', 'unsupported_version', 'internal_error', 'policy'] as const)(
  'withdraws a bound page when a returning connection refuses it (%s)', async code => {
    const { virtualConsole } = jsdom;
    const loads = vi.fn();
    virtualConsole.on('jsdomError', loads);
    try {
      // A discarded query parameter makes the replacement observable as a document navigation in jsdom.
      await visit(inbox + '&other=1', subjectsShown);
      await away(20_000);
      const reload = code === 'validation_failed' || code === 'unsupported_version';
      requests.length = 0;
      slow = 1000;
      await reconnect();
      const socket = program.socket();
      act(() => {
        socket.readyState = 1;
        socket.onopen?.();
        if (code === 'policy') program.drop(1008);
        else program.receive('protocol.error', { code, fatal: true, retryable: false, detail: 'Refused', related_message_id: null });
      });
      expect(words('body')).not.toMatch(everything);
      expect(bridgeTransportStore.getState().viewRevision).toBeNull();
      expect(bridgeTransportStore.getState().session).toBeNull();
      expect(loads).not.toHaveBeenCalled();
      await advance(5000);
      expect(program.socket()).toBe(socket);
      expect(requests.filter(path => path === '/api/v1/startup/readiness')).toHaveLength(reload ? 1 : 0);
      expect(loads).toHaveBeenCalledTimes(reload ? 1 : 0);
      if (reload) {
        expect(sessionStorage.getItem('bridge-replaced')).toBe(binding);
        // A newly served page that gets the same refusal cannot reload forever.
        cleanup();
        bridgeTransportStore.reset();
        program.stop();
        run(binding);
        program.answers = false;
        await visit(inbox + '&other=1');
        act(() => {
          program.socket().readyState = 1;
          program.socket().onopen?.();
          program.receive('protocol.error', { code, fatal: true, retryable: false, detail: 'Refused', related_message_id: null });
        });
        await advance(5000);
        expect(loads).toHaveBeenCalledTimes(1);
        expect(program.sockets).toHaveLength(1);
      }
    } finally { virtualConsole.off('jsdomError', loads); }
  },
);

it('keeps the subject when going back to the chat list on a phone while disconnected', async () => {
  phone();
  await visit(inbox, /Words of chat-1/);
  fireEvent.click(screen.getByRole('button', { name: 'What you’ve talked about' }));
  await vi.waitFor(async () => { await advance(100); expect(words()).toMatch(subjectsShown); });
  await away(20_000);
  const backToList = screen.getByRole('button', { name: 'Back to conversations' });
  fireEvent.click(backToList);
  const here = screen.getByRole('button', { name: /Conversation with Alex/ });
  expect(document.activeElement).toBe(here);
  expect(screen.getByRole('button', { name: /Conversation with Robin/ }).getAttribute('aria-disabled')).toBe('true');
  fireEvent.keyDown(here, { key: 'Enter' });
  expect(document.activeElement).toBe(backToList);
  expect(screen.getByRole('button', { name: 'Hide what you’ve talked about' })).toBeTruthy();
  expect(words()).toMatch(subjectsShown);
  expect(words()).not.toContain('Finding subjects…');
});
