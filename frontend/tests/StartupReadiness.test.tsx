import { webcrypto } from 'node:crypto';
import { act, cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { analyticsUpdateFixture } from './analyticsFixture';
import { checkpointReads, programFixture, type Stores } from './programFixture';
import { answer, catalog, context, evidence, NOW, plan, thread } from './questionFixture';
import { reportFixture, reportRequest } from './recurringMentionsFixture';
import snapshotFrame from '../../shared/fixtures/protocol/v2/state.snapshot.json';
import { App } from '../src/App';
import { AppAppBar } from '../src/layouts/AppAppBar';
import { createRecurringMentionsClient } from '../src/analytics/recurringMentions';
import { PaidRecurringReport } from '../src/components/analytics/PaidRecurringReport';
import { RecurringMentionsReport } from '../src/components/analytics/RecurringMentionsReport';
import { isBrainToBridgeMessage } from '../src/protocol/parse';
import { acceptReadiness, connectionLost, namedStep, onResultsRemoved, readiness as snapshot, recheck, startReadiness } from '../src/services/startupReadiness';
import { presentFreshness } from '../src/utils/freshnessPresentation';
import { createMessageApi } from '../src/services/messageApi';
import { createQuestionStore } from '../src/store/questionStore';
import { createQuestionApi } from '../src/services/questionApi';
import { analyticsStore, analyticsStoreActions } from '../src/store/analyticsStore';
import { bridgeTransportStore } from '../src/store/transportStore';
import { findingsAccount, identity } from '../src/story-only/findingsFixtures';
import AnalyticsView from '../src/views/AnalyticsView';
import OperatorInboxView from '../src/views/OperatorInboxView';

const binding = 'workspace';
vi.mock('../src/config/fastapiConfig', () => ({
  getConfig: () => ({ FASTAPI_WS_URL: '/ws/bridge', BRIDGE_AUTH_TICKET: 'fixture', BRIDGE_ROLE: 'creator',
    CREATOR_ID: findingsAccount, BRIDGE_BINDING: binding }),
}));
vi.mock('../src/routing/AppRouter', () => ({
  AppRouter: () => {
    const client = createRecurringMentionsClient();
    return <><AppAppBar onDrawerToggle={() => {}} /><button>Keep focus</button>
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
const quitAndOpen = 'Quit the app from its tray icon, then open it to try again.';
const keepsTrying = 'The app keeps trying.';
const starting = () => Response.json({ detail: 'starting' }, { status: 503 });
const everyStore = (state: string) => ({ inbox: state, findings: state, analytics: state });
let program: ReturnType<typeof programFixture>;
let metrics: () => Response;
let history: () => Response;
const request = vi.fn<typeof fetch>();
const advance = async (ms = 0) => { await act(() => vi.advanceTimersByTimeAsync(ms)); };
const asked = () => request.mock.calls.map(([path, init]) => `${init?.method ?? 'GET'} ${path}`).filter(name => !(name in checkpointReads));
const push = async (changes: Partial<Stores>) => { act(() => program.push(changes)); await advance(); };
async function open(changes: Partial<Stores> = {}) {
  Object.assign(program.stores, changes);
  render(<App />);
  const button = screen.getByText('Keep focus');
  button.focus();
  await advance();
  return button;
}
/** The header stands on the page for a wide and for a narrow window. */
const header = 2;
function status(text: string, count = 1) {
  const elements = screen.queryAllByText(text, { ignore: '[data-reserved-region="freshness-status"] *' });
  expect(elements.length).toBe(count);
  for (const element of elements) expect(element.closest('header [aria-live="polite"], [role="status"][aria-live="polite"]')).toBeTruthy();
}

/** The card of each failure: what failed, then what to do. */
const failures = () => screen.queryAllByRole('alert').map(card => [...card.querySelectorAll('h2, p')].map(line => line.textContent).join('|'));

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(0);
  vi.spyOn(Math, 'random').mockReturnValue(0.5);
  vi.stubGlobal('crypto', webcrypto);
  program = programFixture(findingsAccount, binding, everyStore('starting'));
  metrics = () => Response.json(analyticsUpdateFixture());
  history = starting;
  request.mockReset().mockImplementation(async (path, init) => {
    const url = new URL(String(path), window.location.origin);
    if (url.pathname.endsWith('/full')) return metrics();
    if (url.pathname.endsWith('/messages')) return history();
    if (url.pathname.endsWith('/recurring-mentions')) return Response.json(reportFixture());
    if (init?.signal?.aborted) throw new DOMException('Cancelled', 'AbortError');
    return new Response(null, { status: 404 });
  });
  vi.stubGlobal('fetch', request);
  vi.stubGlobal('WebSocket', program.WebSocket);
});
afterEach(() => {
  cleanup();
  program.stop();
  bridgeTransportStore.reset();
  vi.restoreAllMocks();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it('shows starting in polite reserved regions without alerts or moving focus', async () => {
  const focus = await open();
  status(inbox);
  // The Summary opens with its cards in place and says what is coming after 2 seconds.
  status(analytics, 0);
  status(report, 2);
  await advance(2000);
  status(analytics, header);
  expect(screen.getByText(inbox).closest('[data-reserved-region="inbox-notice"]')).toBeTruthy();
  expect(screen.queryByRole('alert')).toBeNull();
  expect(document.activeElement).toBe(focus);
});

it('connects at once, takes every state from the connection and asks for nothing until the inbox opens', async () => {
  const focus = await open();
  expect(program.opened).toEqual([0]);
  await advance(60_000);
  expect(request).not.toHaveBeenCalled();
  await push({ analytics: 'ready' });
  expect(analyticsStore.getState().state.data).toBeTruthy();
  expect(screen.queryByText(analytics)).toBeNull();
  status(inbox);
  // The session is held back until the inbox is open, so no command and no read uses it before that.
  expect(bridgeTransportStore.getState().session).toBeNull();
  expect(program.sent().map(({ type }) => type)).toEqual(['bridge.hello']);
  await push({ inbox: 'ready' });
  expect(bridgeTransportStore.getState()).toMatchObject({ connection: 'connected', readModelState: 'realtime' });
  expect(screen.queryByText(inbox)).toBeNull();
  expect(document.activeElement).toBe(focus);
  await push({ findings: 'ready' });
  await advance(1000);
  request.mockClear();
  await advance(120_000);
  expect(asked()).toEqual([]);
  expect(program.opened).toEqual([0]);
});

it('names a check in the place of the general line after two seconds of it', async () => {
  await open({ steps: everyStore('messages_check') });
  const line = screen.getByText(inbox);
  await advance(1999);
  expect(line.textContent).toBe(inbox);
  expect(screen.queryByText('Checking your messages…')).toBeNull();
  await advance(1);
  expect(line.isConnected).toBe(true);
  expect(line.textContent).toBe('Checking your messages…');
  status('Checking your messages…', 3 + header);
  for (const general of [inbox, analytics, report]) expect(screen.queryByText(general)).toBeNull();
  // The first line stays for its second, and the next one comes after its own two.
  await push({ steps: { inbox: 'inbox_check', findings: 'analytics_check', analytics: 'analytics_check' } });
  await advance(999);
  expect(line.textContent).toBe('Checking your messages…');
  await advance(1);
  expect(line.textContent).toBe(inbox);
  await advance(999);
  expect(line.textContent).toBe(inbox);
  await advance(1);
  expect(line.textContent).toBe('Checking your inbox…');
  status('Checking your analytics…', 2 + header);
  await push(everyStore('ready'));
  expect(screen.queryByText(/^Checking your/)).toBeNull();
  expect(screen.queryByText(inbox)).toBeNull();
});

it.each([1500, 1999])('says nothing extra for a step that ends after %i ms', async end => {
  await open({ steps: everyStore('messages_check') });
  const line = screen.getByText(inbox);
  const said = new Set<string | null>();
  const observer = new MutationObserver(() => said.add(line.textContent));
  observer.observe(line, { characterData: true, childList: true, subtree: true });
  await advance(end);
  await push({ steps: undefined });
  await advance(6000);
  observer.disconnect();
  expect(line.textContent).toBe(inbox);
  expect([...said]).toEqual([]);
});

it('takes a line back while the program is away, and names the step again only after two more seconds', async () => {
  await open({ steps: everyStore('messages_check') });
  const line = screen.getByText(inbox);
  await advance(2000);
  expect(line.textContent).toBe('Checking your messages…');
  program.running = false;
  act(() => program.drop());
  await advance(1000);
  expect(line.textContent).toBe(inbox);
  await advance(10_000);
  expect(line.textContent).toBe(inbox);
  program.running = true;
  while (program.socket().readyState !== 1) await advance(1);
  await advance(1999);
  expect(line.textContent).toBe(inbox);
  await advance(1);
  expect(line.textContent).toBe('Checking your messages…');
});

it('names the update of the inbox for the inbox alone and keeps the general line for a step without words', async () => {
  await open({ steps: { inbox: 'inbox_update', analytics: 'granted', findings: 'toString' } });
  await advance(2000);
  status('Updating your inbox…');
  status(analytics, header);
  status(report, 2);
});

it('takes a step from the connection, by the time that has passed and whatever the clock says', async () => {
  const known = { binding: 'fixture', inbox: 'ready', findings: 'starting' } as const;
  const frame = { ...known, analytics: 'starting' } as const;
  const valid = (startup: object) => isBrainToBridgeMessage({ type: 'system.state', message_id: crypto.randomUUID(), protocol_version: '2', payload: {
    creator_account_id: findingsAccount, processing_mode: 'realtime', readiness: 'ready', updated_at: new Date().toISOString(),
    detail: null, startup } });
  // The service's model takes and refuses the same values (tests/test_startup_review_regressions.py).
  expect([everyStore('analytics_check'), { inbox: 'inbox_update' }, {}, { inbox: '' }, { vault: 'inbox_check' }, { inbox: true }, null]
    .map(steps => valid({ ...frame, steps }))).toEqual([true, true, true, false, false, false, false]);
  expect([known, { ...frame, retrying: true }, { ...frame, retrying: 'yes' }].map(valid)).toEqual([true, true, false]);
  const stop = startReadiness(vi.fn(), 'fixture');
  const step = everyStore('analytics_check');
  try {
    acceptReadiness({ ...frame, steps: step });
    vi.setSystemTime(Date.now() + 3_600_000);
    acceptReadiness({ ...frame, steps: step });
    await advance(1999);
    expect(namedStep('analytics')).toBeUndefined();
    await advance(1);
    expect([namedStep('analytics'), namedStep('findings'), namedStep('fan')]).toEqual(Array(3).fill('analytics_check'));
    expect(namedStep('inbox')).toBeUndefined();
    // The same step ends and begins again within the line's second: the line stays, and stays on.
    await advance(100);
    acceptReadiness(frame);
    expect(namedStep('analytics')).toBe('analytics_check');
    await advance(200);
    acceptReadiness({ ...frame, steps: step });
    // At the end of the line's second, just before the step's second run is two seconds old, and after it.
    for (const ms of [700, 1299, 5000]) {
      await advance(ms);
      expect(namedStep('analytics')).toBe('analytics_check');
    }
    // A step that ends for good keeps its line to the end of that second and no longer.
    acceptReadiness(frame);
    expect(namedStep('analytics')).toBeUndefined();
    // On a lost connection nothing is known, so a line stays for its second only, and a ready store has none.
    acceptReadiness({ ...frame, steps: step });
    await advance(2000);
    expect(namedStep('analytics')).toBe('analytics_check');
    connectionLost();
    await advance(1000);
    expect(namedStep('analytics')).toBeUndefined();
    acceptReadiness({ ...frame, steps: step });
    await advance(2000);
    expect(namedStep('analytics')).toBe('analytics_check');
    acceptReadiness({ ...frame, findings: 'ready', analytics: 'ready' });
    expect(namedStep('analytics')).toBeUndefined();
  } finally { stop(); }
});

it.each(['one second into a step', 'after its line appeared'])('takes the lines back on a close that ends the connection, %s', async when => {
  await open({ inbox: 'ready', steps: everyStore('analytics_check') });
  await advance(when.startsWith('one') ? 1000 : 2000);
  expect(namedStep('analytics')).toBe(when.startsWith('one') ? undefined : 'analytics_check');
  act(() => {
    program.receive('protocol.error', { code: 'identity_conflict', fatal: true, retryable: false, detail: 'Identity conflict', related_message_id: null });
    program.drop(1002);
  });
  await advance(1000);
  expect(namedStep('analytics')).toBeUndefined();
  await advance(10_000);
  expect(namedStep('analytics')).toBeUndefined();
  // The close ended the connection: no other one was opened.
  expect(program.sockets).toHaveLength(1);
});

it('refuses a page from an earlier start of the service before it reads any state', async () => {
  // Every start of the service gives its pages another binding, so a page that the previous version
  // served is turned away at its first connection.
  program = programFixture(findingsAccount, 'this-start', { ...everyStore('ready'), steps: everyStore('analytics_check') });
  vi.stubGlobal('WebSocket', program.WebSocket);
  await open();
  await advance(30_000);
  expect(bridgeTransportStore.getState()).toMatchObject({ protocolError: null, session: null, conversations: [] });
  expect(snapshot()?.inbox).not.toBe('ready');
  expect(program.sockets).toHaveLength(1);
  // It asks once whether its cookie has a session with the new start, which gives it a new page. This one has none.
  expect(screen.getByText('You were signed out.')).toBeTruthy();
  expect(request.mock.calls.map(([path, init]) => [path, init?.method])
    .filter(([path]) => String(path).includes('readiness'))).toEqual([['/api/v1/startup/readiness', 'HEAD']]);
  // A frame for another binding is dropped whole, with or without steps.
  expect(acceptReadiness({ binding: 'this-start', inbox: 'ready', findings: 'starting', analytics: 'starting',
    steps: everyStore('analytics_check') })).toBe(false);
  expect(snapshot()?.steps).toBeUndefined();
});

it('stays quiet and keeps the state through a connection that is dropped while the inbox opens', async () => {
  await open();
  const labels: string[] = [];
  const connections: string[] = [];
  const unsubscribe = bridgeTransportStore.subscribe(() => {
    const { connection } = bridgeTransportStore.getState();
    connections.push(connection);
    labels.push(presentFreshness({ bridge: connection, snapshotUsable: false, freshness: null, now: new Date(), timeZone: 'UTC' }).label);
  });
  program.running = false;
  act(() => program.drop());
  await advance(15_000);
  status(inbox);
  program.running = true;
  await push({ inbox: 'ready' });
  await advance(2000);
  unsubscribe();
  expect(connections).not.toContain('error');
  expect(labels).not.toContain('Status connection interrupted');
  expect(screen.queryByText(inbox)).toBeNull();
  expect(request.mock.calls.filter(([path]) => String(path).includes('readiness'))).toEqual([]);
});

it('returns to starting on a message read and repeats the read only after readiness', async () => {
  await open(everyStore('ready'));
  const page = thread();
  const read = createMessageApi().getPage({ conversationId: page.conversation_id }).catch(() => null);
  program.stores.inbox = 'starting';
  await advance(2000);
  status(inbox);
  expect(request.mock.calls.filter(([url]) => String(url).includes('/messages'))).toHaveLength(1);
  expect(screen.queryByText(analytics)).toBeNull();
  history = () => Response.json(page);
  await push({ inbox: 'ready' });
  await advance(50);
  expect((await read)?.conversation_id === page.conversation_id).toBe(true);
  expect(screen.queryByText(inbox)).toBeNull();
  expect(request.mock.calls.filter(([url]) => String(url).includes('/messages'))).toHaveLength(2);
});

it('uses unavailable copy only for a reported failure and recovers from it', async () => {
  await open(everyStore('unavailable'));
  expect(failures().sort()).toEqual([
    `We couldn’t open your analytics.|${quitAndOpen}`, `We couldn’t open your inbox.|${quitAndOpen}`,
    `We couldn’t open your report.|${quitAndOpen}`, `We couldn’t open your report.|${quitAndOpen}`,
  ]);
  expect(screen.getByText('Change dates').closest('[inert]')).toBeTruthy();
  await push(everyStore('ready'));
  await advance(50);
  expect(screen.queryByText(/Quit the app/)).toBeNull();
  expect(program.sockets).toHaveLength(1);
});

it('asks for a restart only for a failure that does not end by itself', async () => {
  await open({ inbox: 'ready', findings: 'unavailable', analytics: 'unavailable', retrying: true });
  const cards = (advice: string) => [`We couldn’t open your analytics.|${advice}`, ...Array(2).fill(`We couldn’t open your report.|${advice}`)];
  const heading = screen.getByRole('heading', { name: 'We couldn’t open your analytics.' });
  expect(failures().sort()).toEqual(cards(keepsTrying));
  expect(screen.queryByText(/Quit the app/)).toBeNull();
  await push({ retrying: undefined });
  expect(heading.isConnected).toBe(true);
  expect(failures().sort()).toEqual(cards(quitAndOpen));
  expect(document.body.textContent).not.toContain(keepsTrying);
  await push({ retrying: true });
  expect(screen.queryByText(/Quit the app/)).toBeNull();
});

it('leaves no connection, request or timer behind on teardown', async () => {
  await open();
  cleanup();
  expect(program.socket().close).toHaveBeenCalled();
  program.stop();
  await advance(1000);
  expect(vi.getTimerCount()).toBe(0);
  await advance(60_000);
  expect(program.sockets).toHaveLength(1);
  expect(request).not.toHaveBeenCalled();
});

it('never converts elapsed time into an error or estimate', async () => {
  await open();
  await advance(600000);
  status(inbox);
  status(analytics, header);
  status(report, 2);
  expect(screen.queryByText(/longer than|too long|try again|couldn.t|minutes?|seconds?/i)).toBeNull();
  expect(screen.queryByRole('alert')).toBeNull();
});

it('waits out a starting report read and retries the original page', async () => {
  await open(everyStore('ready'));
  const read = vi.fn<typeof fetch>().mockResolvedValueOnce(starting()).mockResolvedValueOnce(Response.json(reportFixture()));
  await push({ findings: 'starting', analytics: 'starting' });
  const result = createRecurringMentionsClient(read).report(reportRequest, new AbortController().signal).catch(() => null);
  await advance(60000);
  status(report, 2);
  expect(read).toHaveBeenCalledTimes(0);
  await push({ findings: 'ready', analytics: 'ready' });
  // The answer can be older than the state, so a refusal waits for the next one.
  expect(read).toHaveBeenCalledTimes(1);
  status(report, 2);
  await push({});
  await advance(50);
  expect(await result).toMatchObject({ availability: 'available' });
  expect(read.mock.calls[0][0]).toBe(read.mock.calls[1][0]);
});

it('rechecks after a starting analytics response without losing the date range', async () => {
  await open(everyStore('ready'));
  program.stores.analytics = 'starting';
  metrics = starting;
  const range = { startDate: '2026-06-01', endDate: '2026-06-30' };
  act(() => { void analyticsStoreActions.setDateRange(range); });
  await advance(60000);
  status(analytics, header);
  expect(screen.getByText('Your replies')).toBeTruthy();
  expect(screen.queryByRole('alert')).toBeNull();
  const updated = analyticsUpdateFixture();
  updated.graph!.node_count = 7;
  updated.graph!.node_counts_by_kind.message = 4;
  metrics = () => Response.json(updated);
  await push({ analytics: 'ready' });
  await advance(50);
  const ranged = request.mock.calls.map(([url]) => new URL(String(url), window.location.origin))
    .filter(url => url.pathname.endsWith('/full') && url.searchParams.get('start_date')?.startsWith('2026'));
  expect(ranged).toHaveLength(2);
  for (const url of ranged) {
    expect(url.searchParams.get('start_date')).toBe('2026-06-01T00:00:00.000Z');
    expect(url.searchParams.get('end_date')).toBe('2026-06-30T23:59:59.999Z');
  }
  expect(analyticsStore.getState().state.data?.graph?.nodeCount).toBe(7);
  expect(analyticsStore.getState().dateRange).toEqual(range);
  expect(screen.queryByText(analytics)).toBeNull();
});

it('ends an unauthorized session without trying again', async () => {
  program.answers = false;
  await open();
  const socket = program.socket();
  socket.readyState = 1;
  act(() => {
    socket.onopen?.();
    program.receive('protocol.error', { code: 'unauthorized', fatal: true, retryable: false, detail: 'Ended', related_message_id: null });
    program.drop(1002);
  });
  await advance(60000);
  expect(screen.queryByText('You were signed out.')).toBeTruthy();
  expect(program.sockets).toHaveLength(1);
});

it('does not spend the quote deadline waiting for analytics', async () => {
  await open(everyStore('ready'));
  const read = vi.fn<typeof fetch>().mockResolvedValueOnce(starting()).mockResolvedValueOnce(Response.json(evidence()));
  program.stores.analytics = 'starting';
  const api = createQuestionApi({ fetcher: read, csrf: () => 'fixture' });
  const result = api.evidence(evidence().reference).catch(() => null);
  await advance(90000);
  expect(read).toHaveBeenCalledTimes(1);
  status(analytics, header);
  await push({ analytics: 'ready' });
  await advance(50);
  expect(Boolean(await result)).toBe(true);
  expect(read).toHaveBeenCalledTimes(2);
});

it.each(['storage_unavailable', 'projection_unavailable', 'analytics_projection_storage_unavailable'])(
  'identifies a failed data store from %s without exposing the code', async detail => {
    await open(everyStore('ready'));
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
    expect(failures()).toEqual([`We couldn’t open your ${analyticsFailure ? 'analytics' : 'inbox'}.|${quitAndOpen}`]);
    expect(screen.queryByText(detail)).toBeNull();
    abort.abort();
    await advance(2000);
    if (!analyticsFailure) expect(request.mock.calls.filter(([url]) => String(url).includes('/messages'))).toHaveLength(1);
  },
);

async function openPublicationWorkspace(analytics: 'starting' | 'ready') {
  program.answers = false;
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
  await open({ inbox: 'ready', findings: analytics, analytics });
  return {
    connect() {
      // The program reads the publications after the list.
      program.publications = undefined;
      act(() => program.answer());
      expect(program.sent()[0].payload.capabilities).toContain('analytics.heads');
    },
    publish(metrics: string | undefined, findings: number, state: 'starting' | 'ready', removals?: number) {
      publication = { ...identity, publication_revision: findings };
      program.publications = { ...(metrics && { metrics }), findings: String(findings) };
      act(() => {
        program.checkpoint();
        program.push({ findings: state, analytics: state, removals });
      });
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
  expect(program.sockets).toHaveLength(1);
});

it('keeps the ready inbox visible while the program is away', async () => {
  await open(everyStore('ready'));
  program.running = false;
  act(() => program.drop());
  await advance(60_000);
  expect(screen.queryByText(inbox)).toBeNull();
  expect(snapshot()).toMatchObject(everyStore('ready'));
});

it('says nothing about the start before the program answers, and asks for it only by connecting', async () => {
  vi.mocked(Math.random).mockReturnValue(0.99);
  program.running = false;
  await open();
  await advance(60_000);
  for (const text of [inbox, analytics, report]) expect(screen.queryByText(text)).toBeNull();
  expect(request).not.toHaveBeenCalled();
  // A program that comes back is found within two seconds, however long it was away.
  program.opened.slice(1).forEach((at, index) =>
    expect(at - program.opened[index]).toBeCloseTo(Math.min(149 * 2 ** index, 2000), -1));
  program.running = true;
  await advance(2000);
  status(inbox);
  const attempts = program.opened.length;
  await push({ inbox: 'ready' });
  await advance(60_000);
  expect(program.opened).toHaveLength(attempts);
  expect(bridgeTransportStore.getState().connection).toBe('connected');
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
  expect(program.sockets).toHaveLength(1);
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
      fresh.graph!.node_count = revision + 3;
      fresh.graph!.node_counts_by_kind.message = revision;
      metrics = () => Response.json(fresh);
      workspace.publish(String(revision), revision, 'ready');
      expect(gaps).toEqual([]);
      expect(analyticsStore.getState().publication?.publication_revision).toBe(revision - 1);
      expect(screen.getAllByText('Support').length).toBeGreaterThan(0);
      expect(document.querySelectorAll('[data-visual="reply-metric-value"]')[2].textContent).toContain('1');
      await advance(1);
      expect(analyticsStore.getState().state.data?.graph?.nodeCount).toBe(revision + 3);
      expect(analyticsStore.getState().publication?.publication_revision).toBe(revision);
    }
    act(() => program.drop());
    await advance(150);
    workspace.connect();
    workspace.publish('12', 12, 'ready');
    await advance(1200);
    expect(gaps).toEqual([]);
    expect(ask).toHaveBeenCalledOnce();
  } finally { off.forEach(stop => stop()); close(); }
});

it.each(['state of the start', 'full state'])('clears everything when only the count in the next %s tells of a missed removal', async place => {
  const workspace = await readyWorkspace();
  const { questions, close } = await openQuestion();
  const cleared = new Set<string>();
  const note = (values: object) => { for (const [name, value] of Object.entries(values)) if (!value) cleared.add(name); };
  const off = [
    analyticsStore.subscribe(({ state, publication }) => note({ summary: state.data, publication })),
    questions.subscribe(({ result, source }) => note({ result, source })),
  ];
  try {
    workspace.publish('a', 2, 'ready', 4);
    act(() => program.drop());
    await advance(150);
    if (place !== 'full state') program.stores.removals = 5;
    workspace.connect();
    if (place === 'full state') {
      expect([...cleared]).toEqual([]);
      workspace.publish('a', 2, 'ready', 5);
    }
    expect([...cleared].sort()).toEqual(['publication', 'result', 'source', 'summary']);
    workspace.publish('a', 2, 'ready', 5);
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

it('keeps the analytics when the program can’t say after a reconnect whether they are still true, and reads them again once it can', async () => {
  const workspace = await readyWorkspace();
  const old = analyticsStore.getState();
  act(() => program.drop());
  await advance(150);
  workspace.connect();
  workspace.publish(undefined, 2, 'ready');
  expect(analyticsStore.getState().state.data).toBe(old.state.data);
  expect(analyticsStore.getState().publication).toBe(old.publication);
  workspace.publish('a', 2, 'ready');
  expect(analyticsStore.getState().state.data).toBe(old.state.data);
  await advance(1200);
  expect(analyticsStore.getState().state.data).toBeTruthy();
  expect(analyticsStore.getState().state.data).not.toBe(old.state.data);
});

it.each(['equal', 'metrics', 'findings'])('compares reconnect markers once (%s)', async kind => {
  const workspace = await readyWorkspace();
  workspace.publish('a', 2, 'ready', 4);
  const old = analyticsStore.getState();
  act(() => program.drop());
  await advance(150);
  workspace.connect();
  expect(analyticsStore.getState().state.data).toBe(old.state.data);
  expect(analyticsStore.getState().publication).toBe(old.publication);
  workspace.publish(kind === 'metrics' ? 'b' : 'a', kind === 'findings' ? 3 : 2, 'ready', 4);
  expect(analyticsStore.getState().state.data).toBe(old.state.data);
  expect(analyticsStore.getState().publication).toBe(old.publication);
  await advance(1200);
  expect(analyticsStore.getState().state.data).toBeTruthy();
  if (kind === 'metrics') expect(analyticsStore.getState().state.data).not.toBe(old.state.data);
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
  act(() => program.drop());
  await advance(150);
  workspace.connect();
  workspace.publish('b', 3, 'ready');
  expect(analyticsStore.getState().state.data).toBe(old.state.data);
  expect(analyticsStore.getState().publication).toBe(old.publication);
  await advance(1200);
  expect(analyticsStore.getState().state.data).not.toBe(old.state.data);
  expect(analyticsStore.getState().publication?.publication_revision).toBe(3);
});

it.each(['starting', 'between renders', 'reconnect', 'a removal that is over'])('renews saved results in place after %s', async mode => {
  const workspace = await readyWorkspace(identity.publication_revision);
  const over = mode === 'a removal that is over';
  const publish = (metrics: string, findings: number, state: 'starting' | 'ready', removals: number) =>
    workspace.publish(metrics, findings, state, over ? removals : undefined);
  act(() => publish('a', identity.publication_revision, 'ready', 0));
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
    // Only the number of removals tells of a removal that is already over.
    publish('a', identity.publication_revision, over ? 'ready' : 'starting', 1);
    if (mode === 'between renders') publish('b', identity.publication_revision + 1, 'ready', 1);
  });
  expect(analyticsStore.getState().state.data).toBeNull();
  expect(analyticsStore.getState().publication).toBeNull();
  const waiting = () => {
    expect(screen.queryByText(analytics)).toBeNull();
    expect(screen.getByText('Your replies')).toBeTruthy();
    expect(document.querySelector('[data-visual="reply-coverage-fill"]')).toBeNull();
    const table = screen.getByRole('table', { name: 'Message tone over time data' });
    expect([...table.querySelectorAll('tbody tr')].map(row => row.textContent)).toEqual(['']);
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
  fresh.graph!.node_count = 7;
  fresh.graph!.node_counts_by_kind.message = 4;
  metrics = () => Response.json(fresh);
  if (mode !== 'between renders') publish('b', identity.publication_revision + 1, 'ready', 1);
  waiting();
  held.resolve(Response.json(analyticsUpdateFixture()));
  await advance(1200);
  expect(analyticsStore.getState().state.data?.graph?.nodeCount).toBe(7);
  expect(analyticsStore.getState().publication?.publication_revision).toBe(identity.publication_revision + 1);
  expect(screen.getByRole('table', { name: 'Message tone over time data' }).textContent).not.toContain('—');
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
