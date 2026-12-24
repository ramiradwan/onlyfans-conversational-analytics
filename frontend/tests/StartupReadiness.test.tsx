import { webcrypto } from 'node:crypto';
import { act, cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { analyticsUpdateFixture } from './analyticsFixture';
import { answer, catalog, context, evidence, NOW, plan, thread } from './questionFixture';
import { reportFixture, reportRequest } from './recurringMentionsFixture';
import snapshotFrame from '../../shared/fixtures/protocol/v2/state.snapshot.json';
import { App } from '../src/App';
import { createRecurringMentionsClient } from '../src/analytics/recurringMentions';
import { PaidRecurringReport } from '../src/components/analytics/PaidRecurringReport';
import { RecurringMentionsReport } from '../src/components/analytics/RecurringMentionsReport';
import { acceptReadiness, onResultsRemoved, readiness as snapshot, recheck, startReadiness } from '../src/services/startupReadiness';
import { presentFreshness } from '../src/utils/freshnessPresentation';
import { createMessageApi } from '../src/services/messageApi';
import { createQuestionStore } from '../src/store/questionStore';
import { createQuestionApi } from '../src/services/questionApi';
import type { WebSocketLike } from '../src/services/websocketService';
import { analyticsStore, analyticsStoreActions } from '../src/store/analyticsStore';
import { bridgeTransportStore } from '../src/store/transportStore';
import { findingsAccount, identity } from '../src/story-only/findingsFixtures';
import AnalyticsView from '../src/views/AnalyticsView';
import OperatorInboxView from '../src/views/OperatorInboxView';

let binding: string | undefined;
vi.mock('../src/config/fastapiConfig', () => ({
  getConfig: () => ({ FASTAPI_WS_URL: '/ws/bridge', BRIDGE_AUTH_TICKET: 'fixture', BRIDGE_ROLE: 'creator',
    CREATOR_ID: findingsAccount, BRIDGE_BINDING: binding }),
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
let stores: { inbox: string; findings: string; analytics: string; removals?: number };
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
  binding = undefined;
  vi.useFakeTimers();
  vi.setSystemTime(0);
  vi.spyOn(Math, 'random').mockReturnValue(0.5);
  vi.stubGlobal('crypto', webcrypto);
  stores = { inbox: 'starting', findings: 'starting', analytics: 'starting' };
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
  vi.restoreAllMocks();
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
  expect(checks).toEqual([0, 100, 350, 850, 1350]);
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
  stores = { inbox: 'ready', findings: 'ready', analytics: 'ready' };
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
  stores = { inbox: 'unavailable', findings: 'unavailable', analytics: 'unavailable' };
  await open();
  status('We couldn’t open your inbox. Quit the app from its tray icon, then open it to try again.');
  expect(screen.getByText('Restart the app to open your inbox.')).toBeTruthy();
  expect(screen.getByText('Change dates').closest('[inert]')).toBeTruthy();
  const heading = screen.getByRole('heading', { name: 'We couldn’t open your analytics.' });
  const region = heading.closest('[role="status"][aria-live="polite"]');
  expect(region?.textContent).toContain('Quit the app from its tray icon, then open it to try again.');
  status('We couldn’t open your report. Quit the app from its tray icon, then open it to try again.', 2);
  expect(sockets).toHaveLength(0);
  stores = { inbox: 'ready', findings: 'ready', analytics: 'ready' };
  await advance(8000);
  expect(screen.queryByText(/Quit the app/)).toBeNull();
  expect(sockets).toHaveLength(1);
});

it.each(['starting', 'missed', 'slow', 'stalled'])('serializes discovery through %s readiness and stops when ready', async mode => {
  let stale!: (response: Response) => void;
  readiness = async () => {
    if (mode === 'missed') throw new TypeError();
    if (mode === 'slow') await new Promise(resolve => setTimeout(resolve, 750));
    if (mode === 'stalled') return new Promise(resolve => { stale = resolve; });
    return Response.json(stores);
  };
  const stop = startReadiness(vi.fn());
  try {
    const cost = mode === 'slow' ? 750 : mode === 'stalled' ? 2000 : 0;
    const schedule = [0];
    for (const gap of [100, 250, ...Array(98).fill(500), 10000]) schedule.push(schedule.at(-1)! + cost + gap);
    await advance(schedule.at(-1)! - 1);
    expect(checks).toEqual(schedule.slice(0, -1));
    readiness = async () => Response.json({ inbox: 'ready', findings: 'ready', analytics: 'ready' });
    await advance(1);
    expect(checks).toEqual(schedule);
    expect(snapshot()?.inbox).toBe('ready');
    if (mode === 'stalled') {
      expect(request.mock.calls[schedule.length - 2][1]?.signal?.aborted).toBe(true);
      stale(Response.json(stores));
    }
    await advance(60000);
    expect(checks).toEqual(schedule);
    expect(snapshot()?.analytics).toBe('ready');
  } finally { stop(); }
});

it('keeps a healthy slow body alive and honors a discovery retry limit on resume', async () => {
  readiness = async () => new Response(null, { status: 503, headers: { 'Retry-After': '3' } });
  const stop = startReadiness(vi.fn());
  try {
    await advance();
    window.dispatchEvent(new Event('online'));
    await advance(2999);
    expect(checks).toEqual([0]);
    readiness = async () => {
      const response = Response.json({ inbox: 'ready', findings: 'ready', analytics: 'ready' });
      const json = response.json.bind(response);
      response.json = async () => { await new Promise(resolve => setTimeout(resolve, 1200)); return json(); };
      return response;
    };
    await advance(1000);
    window.dispatchEvent(new Event('online'));
    await advance(201);
    expect(checks).toEqual([0, 3000]);
    expect(request.mock.calls[1][1]?.signal?.aborted).toBe(false);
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
  stores = { inbox: 'ready', findings: 'ready', analytics: 'ready' };
  await open();
  const read = vi.fn<typeof fetch>().mockResolvedValueOnce(starting()).mockResolvedValueOnce(Response.json(reportFixture()));
  stores.findings = stores.analytics = 'starting';
  const result = createRecurringMentionsClient(read).report(reportRequest, new AbortController().signal).catch(() => null);
  await advance(60000);
  status(report, 2);
  expect(read).toHaveBeenCalledTimes(1);
  stores.findings = stores.analytics = 'ready';
  await advance(8000);
  expect(await result).toMatchObject({ availability: 'available' });
  expect(read.mock.calls[0][0]).toBe(read.mock.calls[1][0]);
});

it('rechecks after a starting analytics response without losing the date range', async () => {
  stores = { inbox: 'ready', findings: 'ready', analytics: 'ready' };
  await open();
  stores.analytics = 'starting';
  metrics = starting;
  const range = { startDate: '2026-06-01', endDate: '2026-06-30' };
  act(() => { void analyticsStoreActions.setDateRange(range); });
  await advance(60000);
  expect(screen.queryByText(analytics)).toBeNull();
  expect(screen.getByText('Your replies')).toBeTruthy();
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
  expect(screen.queryByText('You were signed out.')).toBeTruthy();
  expect(checks).toHaveLength(1);
  expect(sockets).toHaveLength(0);
});

it('does not spend the quote deadline waiting for analytics', async () => {
  stores = { inbox: 'ready', findings: 'ready', analytics: 'ready' };
  await open();
  const read = vi.fn<typeof fetch>().mockResolvedValueOnce(starting()).mockResolvedValueOnce(Response.json(evidence()));
  stores.analytics = 'starting';
  const api = createQuestionApi({ fetcher: read, csrf: () => 'fixture' });
  const result = api.evidence(evidence().reference).catch(() => null);
  await advance(90000);
  expect(read).toHaveBeenCalledTimes(1);
  expect(screen.queryByText(analytics)).toBeNull();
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
  finish(Response.json({ inbox: 'ready', findings: 'ready', analytics: 'ready' }));
  await advance(60000);
  expect(sockets).toHaveLength(0);
  expect(checks).toHaveLength(2);
});

it.each(['storage_unavailable', 'projection_unavailable', 'analytics_projection_storage_unavailable'])(
  'identifies a failed data store from %s without exposing the code', async detail => {
    stores = { inbox: 'ready', findings: 'ready', analytics: 'ready' };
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

async function openPublicationWorkspace(analytics: 'starting' | 'ready') {
  binding = 'workspace';
  stores = { inbox: 'ready', findings: analytics, analytics };
  readiness = async () => Response.json(stores, { headers: { 'X-Bridge-Binding': 'workspace' } });
  let publication = identity;
  const previous = request.getMockImplementation()!;
  request.mockImplementation(async (path, init) => {
    const url = new URL(String(path), window.location.origin);
    if (url.pathname.endsWith('/publication')) return Response.json({
      schema_version: 'analytics-findings-readiness.v1', publication,
      availability: 'available', unavailable_reason: null, processing_mode: 'enabled',
      coverage: [{ task: 'message_topics', availability: 'current', eligible_messages: 1, complete_messages: 1,
        partial_messages: 0, pending_messages: 0, failed_messages: 0, unsupported_messages: 0,
        uncertain_messages: 0, scan_complete: true }],
    });
    return previous(path, init);
  });
  await open();
  let socket = sockets[0];
  const receive = (type: string, payload: object) => act(() => socket.onmessage?.({
    data: JSON.stringify({ type, message_id: crypto.randomUUID(), protocol_version: '2', payload }),
  }));
  return {
    connect() {
      socket = sockets.at(-1)!;
      socket.readyState = 1;
      act(() => socket.onopen?.());
      const hello = JSON.parse(vi.mocked(socket.send).mock.calls[0][0]);
      expect(hello.payload.capabilities).toContain('analytics.heads');
      receive('bridge.session', { binding, creator_account_id: findingsAccount, connection_id: crypto.randomUUID(),
        bridge_session_id: hello.payload.bridge_session_id, negotiated_protocol_version: '2', server_version: 'example' });
      receive('state.snapshot', { ...snapshotFrame.payload, creator_account_id: findingsAccount, conversations: [] });
    },
    publish(metrics: string, findings: number, state: 'starting' | 'ready', removals?: number) {
      publication = { ...identity, publication_revision: findings };
      receive('companion.state', { creator_account_id: findingsAccount, revision: 1,
        changed_at: new Date().toISOString(), view_revision: snapshotFrame.payload.view_revision });
      receive('system.state', { creator_account_id: findingsAccount, processing_mode: 'realtime', readiness: 'ready',
        updated_at: new Date().toISOString(), detail: null, publications: { metrics, findings: String(findings) },
        startup: { binding, inbox: 'ready', findings: state, analytics: state, removals } });
    },
  };
}

it('resumes publication notifications with a fresh read after an analytics wait', async () => {
  const workspace = await openPublicationWorkspace('starting');
  const publications = () => request.mock.calls.filter(([url]) => String(url).endsWith('/publication')).length;
  workspace.connect();
  workspace.publish('a', identity.publication_revision, 'starting');
  await advance();
  expect(publications()).toBe(0);
  workspace.publish('a', identity.publication_revision, 'ready');
  await advance(1000);
  const before = publications();
  expect(before).toBeGreaterThan(0);
  expect(analyticsStore.getState().publication).toEqual(identity);
  const client = createRecurringMentionsClient(vi.fn<typeof fetch>().mockResolvedValueOnce(starting())
    .mockResolvedValueOnce(Response.json(reportFixture())));
  const read = client.report(reportRequest, new AbortController().signal);
  await advance();
  expect(snapshot()?.findings).toBe('starting');
  workspace.publish('a', identity.publication_revision + 1, 'starting');
  await advance(2000);
  expect(analyticsStore.getState().publicationStatus).toBe('renewing');
  expect(publications()).toBe(before);
  workspace.publish('a', identity.publication_revision + 1, 'ready');
  await advance(8000);
  await read;
  expect(publications()).toBe(before + 1);
  expect(analyticsStore.getState().publication?.publication_revision).toBe(identity.publication_revision + 1);
  expect(sockets).toHaveLength(1);
});

it('keeps the ready inbox visible through a dropped socket and a missed check', async () => {
  stores = { inbox: 'ready', findings: 'ready', analytics: 'ready' };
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
  stores = { inbox: 'ready', findings: 'ready', analytics: 'ready' };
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
    finish(Response.json({ inbox: 'ready', findings: 'ready', analytics: 'ready' }, { status: code }));
    await advance();
    expect(ended).not.toHaveBeenCalled();
    expect(snapshot()).toMatchObject(stores);
    expect(request.mock.calls[0][1]?.signal?.aborted).toBe(true);
  } finally { stop(); }
});

it('queues both initial notifications over unfinished publication reads', async () => {
  const workspace = await openPublicationWorkspace('ready');
  const previous = request.getMockImplementation()!;
  const finish: (() => void)[] = [];
  const held: string[] = [];
  request.mockImplementation(async (path, init) => {
    const url = new URL(String(path), window.location.origin);
    if (url.pathname.endsWith('/full') || url.pathname.endsWith('/publication')) {
      held.push(url.pathname.split('/').at(-1)!);
      if (held.length <= 2) await new Promise<void>(resolve => finish.push(resolve));
    }
    return previous(path, init);
  });
  workspace.connect();
  await advance();
  workspace.publish('a', identity.publication_revision, 'ready');
  await advance(10);
  expect(held.slice().sort()).toEqual(['full', 'publication']);
  act(() => recheck('analytics', 'starting'));
  await advance(1000);
  expect(snapshot()?.analytics).toBe('starting');
  expect(held).toHaveLength(2);
  workspace.publish('b', identity.publication_revision + 1, 'ready');
  expect(snapshot()?.analytics).toBe('ready');
  await advance(10);
  expect(held).toHaveLength(2);
  finish.forEach(done => done());
  await advance(50);
  for (let turn = 0; turn < 20 && held.length < 4; turn++) await advance(10);
  expect(held.sort()).toEqual(['full', 'full', 'publication', 'publication']);
  expect(sockets).toHaveLength(1);
});

async function readyWorkspace(revision = 2) {
  const workspace = await openPublicationWorkspace('ready');
  workspace.connect();
  workspace.publish('a', revision, 'ready');
  await advance(1200);
  return workspace;
}

async function openQuestion() {
  const ask = vi.fn(async () => answer());
  const questions = createQuestionStore({ ...createQuestionApi(), catalog: async () => catalog, answer: ask, evidence: async () => evidence() });
  const sync = () => {
    const { session, publications, reconnectGrace, connection, readModelState } = bridgeTransportStore.getState();
    questions.actions.setContext({ ...context(), session, publications, reconnectGrace, connection, readModelState });
  };
  sync();
  await advance();
  await questions.actions.run(plan);
  await questions.actions.openSource(evidence().reference);
  const off = bridgeTransportStore.subscribe(sync);
  return { ask, questions, close: () => { off(); questions.actions.dispose(); } };
}

it('keeps values and an open question source through ten ordinary publications', async () => {
  const workspace = await readyWorkspace();
  const { ask, questions, close } = await openQuestion();
  const gaps: string[] = [];
  const off = [
    analyticsStore.subscribe(({ state, publication }) => { if (!state.data || !publication) gaps.push('analytics'); }),
    questions.subscribe(({ result, source }) => { if (!result || !source) gaps.push('question'); }),
  ];
  try {
    for (let revision = 3; revision <= 12; revision++) {
      const fresh = analyticsUpdateFixture();
      fresh.graph.node_count = revision + 3;
      fresh.graph.node_counts_by_kind.message = revision;
      metrics = () => Response.json(fresh);
      workspace.publish(String(revision), revision, 'ready');
      expect(gaps).toEqual([]);
      expect(analyticsStore.getState().publication?.publication_revision).toBe(revision - 1);
      expect(screen.getAllByText('Support').length).toBeGreaterThan(0);
      expect(document.querySelectorAll('[data-visual="reply-metric-value"]')[2].textContent).toContain('1');
      await advance(1);
      expect(analyticsStore.getState().state.data?.graph.nodeCount).toBe(revision + 3);
      expect(analyticsStore.getState().publication?.publication_revision).toBe(revision);
    }
    act(() => sockets[0].onclose?.());
    await advance();
    workspace.connect();
    workspace.publish('12', 12, 'ready');
    await advance(1200);
    expect(gaps).toEqual([]);
    expect(ask).toHaveBeenCalledOnce();
  } finally { off.forEach(stop => stop()); close(); }
});

it.each(['frame', 'check'])('clears everything when only the count in the next %s tells of a missed removal', async place => {
  const workspace = await readyWorkspace();
  const { questions, close } = await openQuestion();
  const cleared = new Set<string>();
  const note = (values: object) => { for (const [name, value] of Object.entries(values)) if (!value) cleared.add(name); };
  const off = [
    analyticsStore.subscribe(({ state, publication }) => note({ summary: state.data, publication })),
    questions.subscribe(({ result, source }) => note({ result, source })),
  ];
  try {
    stores.removals = 4;
    workspace.publish('a', 2, 'ready', 4);
    if (place === 'check') stores.removals = 5;
    act(() => sockets[0].onclose?.());
    await advance();
    if (place === 'frame') {
      workspace.connect();
      expect([...cleared]).toEqual([]);
      workspace.publish('a', 2, 'ready', 5);
    }
    expect([...cleared].sort()).toEqual(['publication', 'result', 'source', 'summary']);
    if (place === 'check') {
      workspace.connect();
      workspace.publish('a', 2, 'ready', 5);
    }
    await advance(1200);
    expect(analyticsStore.getState().state.data).toBeTruthy();
    expect(analyticsStore.getState().publication?.publication_revision).toBe(2);
    expect(questions.getState().result).toBeTruthy();
  } finally { off.forEach(stop => stop()); close(); }
});

it.each(['report_expired', 'report_waiting_for_capture'])('removes the saved report only when it has expired (%s)', async code => {
  const workspace = await readyWorkspace();
  const old = analyticsStore.getState();
  const cleared = vi.fn();
  const off = onResultsRemoved('findings', cleared);
  const previous = request.getMockImplementation()!;
  request.mockImplementation(async (path, init) => String(path).endsWith('/publication')
    ? Response.json({ detail: { code, availability: 'building' } }, { status: 503 }) : previous(path, init));
  try {
    workspace.publish('a', 3, 'ready');
    await advance(1);
    const expired = code === 'report_expired';
    expect(analyticsStore.getState().publication).toBe(expired ? null : old.publication);
    expect(cleared).toHaveBeenCalledTimes(expired ? 1 : 0);
    expect(analyticsStore.getState().state).toBe(old.state);
    await advance(5000);
    expect(analyticsStore.getState().publicationFailed).toBeFalsy();
    expect(cleared).toHaveBeenCalledTimes(expired ? 1 : 0);
    request.mockImplementation(previous);
    workspace.publish('a', 4, 'ready');
    await advance(1);
    expect(analyticsStore.getState().publication?.publication_revision).toBe(4);
  } finally { off(); }
});

it.each(['equal', 'metrics', 'findings'])('compares reconnect markers once (%s)', async kind => {
  const workspace = await readyWorkspace();
  stores.removals = 4;
  workspace.publish('a', 2, 'ready', 4);
  const old = analyticsStore.getState();
  act(() => sockets[0].onclose?.());
  await advance();
  expect(sockets).toHaveLength(2);
  workspace.connect();
  expect(analyticsStore.getState().state.data).toBe(old.state.data);
  expect(analyticsStore.getState().publication).toBe(old.publication);
  workspace.publish(kind === 'metrics' ? 'b' : 'a', kind === 'findings' ? 3 : 2, 'ready', 4);
  expect(analyticsStore.getState().state.data).toBe(kind === 'metrics' ? null : old.state.data);
  expect(analyticsStore.getState().publication).toBe(kind === 'findings' ? null : old.publication);
  await advance(1200);
  expect(analyticsStore.getState().state.data).toBeTruthy();
  if (kind !== 'metrics') expect(analyticsStore.getState().state).toBe(old.state);
  if (kind !== 'findings') expect(analyticsStore.getState().publication).toBe(old.publication);
  expect(analyticsStore.getState().publication?.publication_revision).toBe(kind === 'findings' ? 3 : 2);
  workspace.publish('c', 4, 'ready', 4);
  expect(analyticsStore.getState().state.data).toBeTruthy();
  expect(analyticsStore.getState().publication).toBeTruthy();
});

it('finishes an ordinary update interrupted before its read by a reconnect', async () => {
  const workspace = await readyWorkspace();
  const old = analyticsStore.getState();
  workspace.publish('b', 3, 'ready');
  act(() => sockets[0].onclose?.());
  await advance();
  workspace.connect();
  workspace.publish('b', 3, 'ready');
  expect(analyticsStore.getState().state.data).toBe(old.state.data);
  expect(analyticsStore.getState().publication).toBe(old.publication);
  await advance(1200);
  expect(analyticsStore.getState().state.data).not.toBe(old.state.data);
  expect(analyticsStore.getState().publication?.publication_revision).toBe(3);
});

it.each(['starting', 'between renders', 'reconnect'])('renews saved results in place after %s', async mode => {
  const workspace = await readyWorkspace(identity.publication_revision);
  const old = analyticsStore.getState();
  expect(old.state.data).toBeTruthy();
  expect(old.publication).toBeTruthy();
  const button = screen.getByRole('button', { name: 'Table' });
  act(() => { button.click(); button.focus(); });
  const held = Promise.withResolvers<Response>();
  const fetch = request.getMockImplementation()!;
  request.mockImplementation((path, init) => String(path).endsWith('/full') ? held.promise : fetch(path, init));
  act(() => { void analyticsStoreActions.refresh(); });
  act(() => {
    workspace.publish('a', identity.publication_revision, 'starting');
    if (mode === 'between renders') workspace.publish('b', identity.publication_revision + 1, 'ready');
  });
  expect(analyticsStore.getState().state.data).toBeNull();
  expect(analyticsStore.getState().publication).toBeNull();
  const waiting = () => {
    expect(screen.queryByText(analytics)).toBeNull();
    expect(screen.getByText('Your replies')).toBeTruthy();
    expect(document.querySelector('[data-visual="reply-coverage-fill"]')).toBeNull();
    expect(screen.queryByRole('table', { name: 'Message tone over time data' })).toBeNull();
    expect(document.activeElement).toBe(button);
    expect(button.getAttribute('aria-pressed')).toBe('true');
  };
  waiting();
  if (mode === 'reconnect') {
    const source = bridgeTransportStore;
    const session = source.getState().session!;
    act(() => {
      source.markDisconnected(true);
      source.acceptSession({ ...session, connection_id: crypto.randomUUID() });
      source.applySnapshot({ ...snapshotFrame.payload, creator_account_id: findingsAccount, conversations: [] });
    });
    waiting();
  }
  request.mockImplementation(fetch);
  const fresh = analyticsUpdateFixture();
  fresh.graph.node_count = 7;
  fresh.graph.node_counts_by_kind.message = 4;
  metrics = () => Response.json(fresh);
  if (mode !== 'between renders') workspace.publish('b', identity.publication_revision + 1, 'ready');
  waiting();
  held.resolve(Response.json(analyticsUpdateFixture()));
  await advance(1200);
  expect(analyticsStore.getState().state.data?.graph.nodeCount).toBe(7);
  expect(analyticsStore.getState().publication?.publication_revision).toBe(identity.publication_revision + 1);
  expect(screen.getByRole('table', { name: 'Message tone over time data' })).toBeTruthy();
  expect(document.activeElement).toBe(button);
});

it.each(['building', 'starting', 'limit', 'limit starting', 'timeout'])('retries only the refused question with its original cutoff (%s)', async mode => {
  vi.setSystemTime(NOW);
  const workspace = await readyWorkspace();
  const old = analyticsStore.getState();
  const refused = () => Response.json({ detail: mode.endsWith('starting') ? 'starting' : { availability: 'building' } }, { status: 503 });
  const send = vi.fn<typeof fetch>(async () => mode.startsWith('limit') ? refused() : Response.json(answer()))
    .mockResolvedValueOnce(refused());
  const api = createQuestionApi({ fetcher: send, csrf: () => 'fixture' });
  const first = Promise.withResolvers<void>();
  const questions = createQuestionStore({ ...api, catalog: async () => catalog, answer: async (...args) => {
    try { return await api.answer(...args); } finally { first.resolve(); }
  } });
  const sync = () => questions.actions.setContext({ ...context(), publications: bridgeTransportStore.getState().publications });
  const off = bridgeTransportStore.subscribe(sync);
  try {
    sync();
    await advance();
    const run = questions.actions.run(plan);
    await first.promise;
    await advance();
    expect(snapshot()?.analytics).toBe('ready');
    expect(analyticsStore.getState().state.data).toBe(old.state.data);
    expect(analyticsStore.getState().publication).toBe(old.publication);
    workspace.publish('a', 2, 'ready');
    await advance(mode === 'timeout' ? 19999 : 1);
    expect(send).toHaveBeenCalledOnce();
    if (mode === 'timeout') await advance(1);
    else if (mode.endsWith('starting')) {
      workspace.publish('a', 2, 'starting');
      workspace.publish('a', 2, 'ready');
    } else workspace.publish('b', 3, 'ready');
    await advance();
    expect(send).toHaveBeenCalledTimes(2);
    if (mode.startsWith('limit')) {
      workspace.publish('c', 4, 'ready');
      await advance(40000);
      expect(send).toHaveBeenCalledTimes(3);
      expect(questions.getState().status).not.toBe('running');
    } else {
      await run;
      expect(questions.getState().result).toEqual(answer());
    }
    for (const [, init] of send.mock.calls) expect(JSON.parse(String(init?.body))).toEqual(plan);
  } finally { off(); questions.actions.dispose(); }
});
