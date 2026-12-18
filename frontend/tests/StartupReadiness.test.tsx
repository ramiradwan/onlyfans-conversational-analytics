import { webcrypto } from 'node:crypto';
import { act, cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { analyticsUpdateFixture } from './analyticsFixture';
import { evidence, thread } from './questionFixture';
import { reportFixture, reportRequest } from './recurringMentionsFixture';
import { App } from '../src/App';
import { createRecurringMentionsClient } from '../src/analytics/recurringMentions';
import { PaidRecurringReport } from '../src/components/analytics/PaidRecurringReport';
import { RecurringMentionsReport } from '../src/components/analytics/RecurringMentionsReport';
import { readiness as snapshot, recheck, startReadiness } from '../src/services/startupReadiness';
import { presentFreshness } from '../src/utils/freshnessPresentation';
import { createMessageApi } from '../src/services/messageApi';
import { createQuestionApi } from '../src/services/questionApi';
import type { WebSocketLike } from '../src/services/websocketService';
import { analyticsStore, analyticsStoreActions } from '../src/store/analyticsStore';
import { bridgeTransportStore } from '../src/store/transportStore';
import { findingsAccount, identity } from '../src/story-only/findingsFixtures';
import AnalyticsView from '../src/views/AnalyticsView';
import OperatorInboxView from '../src/views/OperatorInboxView';

vi.mock('../src/config/fastapiConfig', () => ({
  getConfig: () => ({ FASTAPI_WS_URL: '/ws/bridge', BRIDGE_AUTH_TICKET: 'fixture', BRIDGE_ROLE: 'creator',
    CREATOR_ID: findingsAccount }),
}));
vi.mock('../src/routing/AppRouter', () => ({
  AppRouter: () => {
    const client = createRecurringMentionsClient();
    return <><button>Keep focus</button>
      <OperatorInboxView recurringWorkspace={false} />
      <AnalyticsView />
      <PaidRecurringReport account={findingsAccount} profile={identity.profile_sha256.slice(7)} scope="fixture"
        client={client} files={{ phase: 'ready', operation: null }} checkAccess={vi.fn()} />
      <RecurringMentionsReport account={findingsAccount} baseline={null} client={client} onRefreshBaseline={vi.fn()} />
    </>;
  },
}));

const inbox = 'Opening your inbox…';
const analytics = 'Getting your analytics ready…';
const report = 'Getting your report ready…';
const starting = () => Response.json({ detail: 'starting' }, { status: 503 });
const sockets: WebSocketLike[] = [];
const opened: number[] = [];
const checks: number[] = [];
let stores: { inbox: string; analytics: string };
let readiness: () => Promise<Response>;
let metrics: () => Response;
let history: () => Response;
const request = vi.fn<typeof fetch>();
const advance = async (ms = 0) => { await act(() => vi.advanceTimersByTimeAsync(ms)); };
async function open() {
  render(<App />);
  const button = screen.getByText('Keep focus');
  button.focus();
  await advance();
  return button;
}
function status(text: string, count = 1) {
  const elements = screen.queryAllByText(text);
  expect(elements.length).toBe(count);
  for (const element of elements) expect(element.closest('[role="status"][aria-live="polite"]')).toBeTruthy();
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(0);
  vi.stubGlobal('crypto', webcrypto);
  stores = { inbox: 'starting', analytics: 'starting' };
  opened.length = sockets.length = checks.length = 0;
  readiness = async () => Response.json(stores);
  metrics = () => Response.json(analyticsUpdateFixture());
  history = starting;
  request.mockReset().mockImplementation(async (path, init) => {
    const url = new URL(String(path), window.location.origin);
    if (url.pathname === '/api/v1/startup/readiness') {
      checks.push(Date.now());
      return readiness();
    }
    if (url.pathname.endsWith('/full')) return metrics();
    if (url.pathname.endsWith('/messages')) return history();
    if (url.pathname.endsWith('/recurring-mentions')) return Response.json(reportFixture());
    if (init?.signal?.aborted) throw new DOMException('Cancelled', 'AbortError');
    return new Response(null, { status: 404 });
  });
  vi.stubGlobal('fetch', request);
  vi.stubGlobal('WebSocket', class {
    constructor() {
      const socket = { readyState: 0, onopen: null, onerror: null, onclose: null, onmessage: null, close: vi.fn(), send: vi.fn() };
      opened.push(Date.now());
      sockets.push(socket);
      return socket;
    }
  });
});
afterEach(() => {
  cleanup();
  bridgeTransportStore.reset();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it('shows starting in polite reserved regions without alerts or moving focus', async () => {
  const focus = await open();
  status(inbox);
  status(analytics);
  status(report, 2);
  expect(screen.getByText(inbox).closest('[data-reserved-region="inbox-notice"]')).toBeTruthy();
  expect(screen.getByText(analytics).closest('[data-reserved-region="analytics-content"]')).toBeTruthy();
  expect(screen.queryByRole('alert')).toBeNull();
  expect(document.activeElement).toBe(focus);
  expect(request.mock.calls[0]).toMatchObject(['/api/v1/startup/readiness', { cache: 'no-store', credentials: 'same-origin' }]);
  expect(request.mock.calls.filter(([url]) => String(url).includes('/insights/'))).toHaveLength(0);
});

it('recovers automatically for each store and stops checking once both are ready', async () => {
  const focus = await open();
  expect(analyticsStore.getState().state.data).toBeNull();
  stores.analytics = 'ready';
  await advance(1000);
  expect(analyticsStore.getState().state.data).toBeTruthy();
  expect(screen.queryByText(analytics)).toBeNull();
  status(inbox);
  stores.inbox = 'ready';
  await advance(2000);
  expect(screen.queryByText(inbox)).toBeNull();
  expect(document.activeElement).toBe(focus);
  await advance(90000);
  expect(checks).toEqual([0, 800, 1600]);
});

it('opens no WebSocket before inbox readiness and ignores a refused upgrade while starting', async () => {
  await open();
  expect(sockets).toHaveLength(0);
  stores.inbox = 'ready';
  await advance(1000);
  expect(sockets).toHaveLength(1);
  stores.inbox = 'starting';
  const connections: string[] = [];
  const unsubscribe = bridgeTransportStore.subscribe(() => connections.push(bridgeTransportStore.getState().connection));
  act(() => { sockets[0].onerror?.(); sockets[0].onclose?.(); });
  await advance(15000);
  unsubscribe();
  expect(connections).not.toContain('error');
  expect(sockets).toHaveLength(1);
  status(inbox);
  stores.inbox = 'ready';
  await advance(8000);
  expect(sockets).toHaveLength(2);
});

it('returns to starting on a message read and repeats the read only after readiness', async () => {
  stores = { inbox: 'ready', analytics: 'ready' };
  await open();
  const page = thread();
  const read = createMessageApi().getPage({ conversationId: page.conversation_id }).catch(() => null);
  stores.inbox = 'starting';
  await advance(2000);
  status(inbox);
  expect(request.mock.calls.filter(([url]) => String(url).includes('/messages'))).toHaveLength(1);
  expect(screen.queryByText(analytics)).toBeNull();
  history = () => Response.json(page);
  stores.inbox = 'ready';
  await advance(8000);
  expect((await read)?.conversation_id === page.conversation_id).toBe(true);
  expect(screen.queryByText(inbox)).toBeNull();
  expect(request.mock.calls.filter(([url]) => String(url).includes('/messages'))).toHaveLength(2);
});

it('uses unavailable copy only for a reported failure and recovers from it', async () => {
  stores = { inbox: 'unavailable', analytics: 'unavailable' };
  await open();
  status('We couldn’t open your inbox. Quit the app from its tray icon, then open it to try again.');
  const heading = screen.getByRole('heading', { name: 'We couldn’t open your analytics.' });
  const region = heading.closest('[role="status"][aria-live="polite"]');
  expect(region?.textContent).toContain('Quit the app from its tray icon, then open it to try again.');
  status('We couldn’t open your report. Quit the app from its tray icon, then open it to try again.', 2);
  expect(sockets).toHaveLength(0);
  stores = { inbox: 'ready', analytics: 'ready' };
  await advance(8000);
  expect(screen.queryByText(/Quit the app/)).toBeNull();
  expect(sockets).toHaveLength(1);
});

it.each(['starting', 'missed', 'slow', 'stalled'])('leaves scheduling headroom through %s readiness and stops when ready', async mode => {
  let stale!: (response: Response) => void;
  const stop = startReadiness(vi.fn());
  try {
    await advance();
    readiness = async () => {
      if (mode === 'missed') throw new TypeError();
      if (mode === 'slow') await new Promise(resolve => setTimeout(resolve, 750));
      if (mode === 'stalled') return new Promise(resolve => { stale = resolve; });
      return Response.json(stores);
    };
    await advance(32000);
    expect(checks).toEqual(Array.from({ length: 41 }, (_, index) => index * 800));
    readiness = async () => Response.json({ inbox: 'ready', analytics: 'ready' });
    await advance(1000);
    expect(checks.at(-1)).toBe(32800);
    expect(snapshot()?.inbox).toBe('ready');
    if (mode === 'stalled') {
      expect(request.mock.calls[40][1]?.signal?.aborted).toBe(true);
      stale(Response.json(stores));
    }
    await advance(60000);
    expect(checks).toHaveLength(42);
    expect(snapshot()?.analytics).toBe('ready');
  } finally { stop(); }
});

it('stops the readiness clock on teardown', async () => {
  await open();
  cleanup();
  await advance(60000);
  expect(checks).toEqual([0]);
});

it('never converts elapsed time into an error or estimate', async () => {
  await open();
  await advance(600000);
  status(inbox);
  status(analytics);
  status(report, 2);
  expect(screen.queryByText(/longer than|too long|try again|couldn.t|minutes?|seconds?/i)).toBeNull();
  expect(screen.queryByRole('alert')).toBeNull();
});

it('waits out a starting report read and retries the original page', async () => {
  stores = { inbox: 'ready', analytics: 'ready' };
  await open();
  const read = vi.fn<typeof fetch>().mockResolvedValueOnce(starting()).mockResolvedValueOnce(Response.json(reportFixture()));
  stores.analytics = 'starting';
  const result = createRecurringMentionsClient(read).report(reportRequest, new AbortController().signal).catch(() => null);
  await advance(60000);
  status(report, 2);
  expect(read).toHaveBeenCalledTimes(1);
  stores.analytics = 'ready';
  await advance(8000);
  expect(await result).toMatchObject({ availability: 'available' });
  expect(read.mock.calls[0][0]).toBe(read.mock.calls[1][0]);
});

it('rechecks after a starting analytics response without losing the date range', async () => {
  stores = { inbox: 'ready', analytics: 'ready' };
  await open();
  stores.analytics = 'starting';
  metrics = starting;
  const range = { startDate: '2026-06-01', endDate: '2026-06-30' };
  act(() => { void analyticsStoreActions.setDateRange(range); });
  await advance(60000);
  status(analytics);
  expect(screen.queryByRole('alert')).toBeNull();
  stores.analytics = 'ready';
  const updated = analyticsUpdateFixture();
  updated.graph.node_count = 7;
  updated.graph.node_counts_by_kind.message = 4;
  metrics = () => Response.json(updated);
  await advance(8000);
  const ranged = request.mock.calls.map(([url]) => new URL(String(url), window.location.origin))
    .filter(url => url.pathname.endsWith('/full') && url.searchParams.has('start_date'));
  expect(ranged).toHaveLength(2);
  for (const url of ranged) {
    expect(url.searchParams.get('start_date')).toBe('2026-06-01T00:00:00.000Z');
    expect(url.searchParams.get('end_date')).toBe('2026-06-30T23:59:59.999Z');
  }
  expect(analyticsStore.getState().state.data?.graph.nodeCount).toBe(7);
  expect(analyticsStore.getState().dateRange).toEqual(range);
  expect(screen.queryByText(analytics)).toBeNull();
});

it('ends an unauthorized session without opening the socket or retrying', async () => {
  readiness = async () => new Response(null, { status: 401 });
  await open();
  await advance(60000);
  expect(screen.queryByText('Your session ended. Sign in to continue.')).toBeTruthy();
  expect(checks).toHaveLength(1);
  expect(sockets).toHaveLength(0);
});

it('does not spend the quote deadline waiting for analytics', async () => {
  stores = { inbox: 'ready', analytics: 'ready' };
  await open();
  const read = vi.fn<typeof fetch>().mockResolvedValueOnce(starting()).mockResolvedValueOnce(Response.json(evidence()));
  stores.analytics = 'starting';
  const api = createQuestionApi({ fetcher: read, csrf: () => 'fixture' });
  const result = api.evidence(evidence().reference).catch(() => null);
  await advance(90000);
  expect(read).toHaveBeenCalledTimes(1);
  status(analytics);
  stores.analytics = 'ready';
  await advance(8000);
  expect(Boolean(await result)).toBe(true);
  expect(read).toHaveBeenCalledTimes(2);
});

it('ignores malformed readiness and does not let a late response open a former session', async () => {
  let finish!: (response: Response) => void;
  readiness = async () => Response.json({ inbox: 'ready' });
  await open();
  expect(sockets).toHaveLength(0);
  readiness = () => new Promise(resolve => { finish = resolve; });
  await advance(1000);
  cleanup();
  finish(Response.json({ inbox: 'ready', analytics: 'ready' }));
  await advance(60000);
  expect(sockets).toHaveLength(0);
  expect(checks).toHaveLength(2);
});

it.each(['storage_unavailable', 'projection_unavailable', 'analytics_projection_storage_unavailable'])(
  'identifies a failed data store from %s without exposing the code', async detail => {
    stores = { inbox: 'ready', analytics: 'ready' };
    await open();
    const analyticsFailure = detail.startsWith('analytics');
    const failure = () => Response.json({ detail }, { status: 503 });
    const abort = new AbortController();
    if (analyticsFailure) {
      metrics = failure;
      act(() => { void analyticsStoreActions.refresh(); });
    } else {
      history = failure;
      void createMessageApi().getPage({ conversationId: 'sample', signal: abort.signal }).catch(() => null);
    }
    await advance();
    status(analyticsFailure ? 'We couldn’t open your analytics.'
      : 'We couldn’t open your inbox. Quit the app from its tray icon, then open it to try again.');
    expect(screen.queryByText(detail)).toBeNull();
    abort.abort();
    await advance(2000);
    if (!analyticsFailure) expect(request.mock.calls.filter(([url]) => String(url).includes('/messages'))).toHaveLength(1);
  },
);

it('resumes publication notifications with a fresh read after an analytics wait', async () => {
  const close = vi.fn();
  const streams = vi.fn();
  vi.stubGlobal('EventSource', class {
    constructor() { streams(); }
    addEventListener() {}
    removeEventListener() {}
    close = close;
  });
  stores = { inbox: 'ready', analytics: 'starting' };
  await open();
  act(() => bridgeTransportStore.setConnection('connected'));
  await advance();
  expect(streams).not.toHaveBeenCalled();
  stores.analytics = 'ready';
  await advance(1000);
  expect(streams).toHaveBeenCalledTimes(1);
  const publications = () => request.mock.calls.filter(([url]) => String(url).endsWith('/publication')).length;
  const before = publications();
  expect(before).toBeGreaterThan(0);
  stores.analytics = 'starting';
  const client = createRecurringMentionsClient(vi.fn<typeof fetch>().mockResolvedValueOnce(starting())
    .mockResolvedValueOnce(Response.json(reportFixture())));
  const read = client.report(reportRequest, new AbortController().signal);
  await advance(2000);
  expect(close).toHaveBeenCalledTimes(1);
  expect(publications()).toBe(before);
  stores.analytics = 'ready';
  await advance(8000);
  await read;
  expect(streams).toHaveBeenCalledTimes(2);
  expect(publications()).toBe(before + 1);
});

it('keeps the ready inbox visible through a dropped socket and a missed check', async () => {
  stores = { inbox: 'ready', analytics: 'ready' };
  await open();
  readiness = async () => { throw new Error('offline'); };
  act(() => sockets[0].onclose?.());
  await advance(1600);
  expect(checks.length).toBeGreaterThan(1);
  expect(screen.queryByText(inbox)).toBeNull();
  expect(snapshot()?.inbox).toBe('ready');
});

it('does not announce opening before a server response', async () => {
  readiness = async () => new Response(null, { status: 500 });
  await open();
  await advance(8000);
  expect(screen.queryByText(inbox)).toBeNull();
  expect(screen.queryByText(analytics)).toBeNull();
  expect(screen.queryAllByText(report)).toHaveLength(0);
  expect(sockets).toHaveLength(0);
});

it('keeps a refused startup connection quiet', async () => {
  stores.inbox = 'ready';
  await open();
  stores.inbox = 'starting';
  const labels: string[] = [];
  const off = bridgeTransportStore.subscribe(() => labels.push(presentFreshness({
    bridge: bridgeTransportStore.getState().connection, snapshotUsable: false, freshness: null,
    now: new Date(), timeZone: 'UTC',
  }).label));
  act(() => { sockets[0].onerror?.(); sockets[0].onclose?.(); });
  await advance(3000);
  off();
  status(inbox);
  expect(labels).not.toContain('Status connection interrupted');
});

it('cancels the accumulated reconnect delay when the inbox becomes ready', async () => {
  stores = { inbox: 'ready', analytics: 'ready' };
  await open();
  for (let attempt = 0; attempt < 7; attempt++) {
    act(() => sockets.at(-1)!.onclose?.());
    await advance(45000);
    expect(sockets.length).toBe(attempt + 2);
  }
  stores.inbox = 'starting';
  act(() => sockets.at(-1)!.onclose?.());
  await advance(1500);
  status(inbox);
  stores.inbox = 'ready';
  await advance(8000);
  expect(sockets.length).toBe(9);
  expect(opened[8] - checks.at(-1)!).toBeGreaterThanOrEqual(0);
  expect(opened[8] - checks.at(-1)!).toBeLessThanOrEqual(1000);
  await advance(45000);
  expect(sockets.length).toBe(9);
});

it.each([200, 401])('ignores a previous readiness owner returning %s', async code => {
  let finish!: (response: Response) => void;
  readiness = () => new Promise(resolve => { finish = resolve; });
  const ended = vi.fn();
  const old = startReadiness(ended);
  readiness = async () => Response.json(stores);
  const stop = startReadiness(ended);
  try {
    await advance();
    old();
    finish(Response.json({ inbox: 'ready', analytics: 'ready' }, { status: code }));
    await advance();
    expect(ended).not.toHaveBeenCalled();
    expect(snapshot()).toEqual(stores);
    expect(request.mock.calls[0][1]?.signal?.aborted).toBe(true);
  } finally { stop(); }
});

it('queues both initial notifications over unfinished publication reads', async () => {
  const handlers = new Map<string, () => void>();
  const streams = vi.fn();
  vi.stubGlobal('EventSource', class {
    constructor() { streams(); }
    addEventListener(name: string, handler: () => void) { handlers.set(name, handler); }
    removeEventListener(name: string) { handlers.delete(name); }
    close() {}
  });
  stores = { inbox: 'ready', analytics: 'ready' };
  await open();
  const previous = request.getMockImplementation()!;
  const finish: (() => void)[] = [];
  const held: string[] = [];
  request.mockImplementation(async (path, init) => {
    const url = new URL(String(path), window.location.origin);
    if (url.pathname.endsWith('/full') || url.pathname.endsWith('/publication')) {
      held.push(url.pathname.split('/').at(-1)!);
      if (held.length <= 2) await new Promise<void>(resolve => finish.push(resolve));
    }
    if (url.pathname.endsWith('/publication')) return Response.json({
      schema_version: 'analytics-findings-readiness.v1', publication: identity,
      availability: 'available', unavailable_reason: null, processing_mode: 'enabled',
      coverage: [{ task: 'message_topics', availability: 'current', eligible_messages: 1, complete_messages: 1,
        partial_messages: 0, pending_messages: 0, failed_messages: 0, unsupported_messages: 0,
        uncertain_messages: 0, scan_complete: true }],
    });
    return previous(path, init);
  });
  act(() => bridgeTransportStore.setConnection('connected'));
  await advance();
  act(() => handlers.get('analytics-changed')!());
  await advance(10);
  expect(held.slice().sort()).toEqual(['full', 'publication']);
  act(() => recheck('analytics', 'starting'));
  await advance(1000);
  expect(streams).toHaveBeenCalledTimes(2);
  act(() => { handlers.get('analytics-changed')!(); handlers.get('findings-changed')!(); });
  await advance(10);
  expect(held).toHaveLength(2);
  finish.forEach(done => done());
  await advance(50);
  for (let turn = 0; turn < 20 && held.length < 4; turn++) await advance(10);
  expect(held.sort()).toEqual(['full', 'full', 'publication', 'publication']);
});
