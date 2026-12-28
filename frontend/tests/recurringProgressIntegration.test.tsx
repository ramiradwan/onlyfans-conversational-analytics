import { acceptReadiness, recheck, startReadiness } from '../src/services/startupReadiness';
import { startWith } from './programFixture';
import { webcrypto } from 'node:crypto';

import { ThemeProvider } from '@mui/material/styles';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import resultExample from '../../shared/nlp/application/v1/fixtures/enrollment-result.json';
import viewExample from '../../shared/nlp/application/v1/fixtures/enrollment-view.json';
import { limitedQuestions, stalledBody } from './questionFixture';
import { normalization, subjectId, reportFixture } from './recurringMentionsFixture';
import { expectedAccountRef } from '../src/analytics/questionContract';
import { createRecurringMentionsClient, parseRecurringReport, type RecurringMentionsClient, type RecurringReportRequest } from '../src/analytics/recurringMentions';
import { parseRecurringProgress, type RecurringProgress } from '../src/analytics/recurringProgress';
import { ReadingRate } from '../src/analytics/recurringReadingRate';
import { parseEnrollmentCommandResult, parseEnrollmentView, textAnalysisDigest, type ClientIntentRecord } from '../src/analytics/textAnalysisContract';
import { reportProgressPresentation } from '../src/components/analytics/reportProgressPresentation';
import { PaidRecurringReport } from '../src/components/analytics/PaidRecurringReport';
import { ReportOverviewRow } from '../src/components/dashboard/ReportOverviewRow';
import * as reportHooks from '../src/hooks/useRecurringReport';
import { websocketService } from '../src/services/websocketService';
import { nlpDependenciesApi, type NlpDependencyStatus, type ReportModelProgress } from '../src/services/nlpDependenciesApi';
import { textAnalysisApi } from '../src/services/textAnalysisApi';
import { analyticsStore, setAnalyticsStoryState } from '../src/store/analyticsStore';
import { bridgeTransportStore, createBridgeTransportStore } from '../src/store/transportStore';
import { useUserStore } from '../src/store/userStore';
import { storyModelAnalyticsModel } from '../src/story-only/analyticsFixtures';
import { identity, findingsAccount, findingsBaselineFixture as baseline, findingsSource, findingsSourceText } from '../src/story-only/findingsFixtures';
import { theme } from '../src/theme';
import AnalyticsView from '../src/views/AnalyticsView';
import { announcements, longGap, pass } from './renewal';

const profile = identity.profile_sha256.slice(7);
const later = { ...identity, publication_revision: 3, publication_id: '1123456789ab4def8123456789abcdef' };
const progress: RecurringProgress = {
  schema_version: 'recurring-views-progress.v2', account_ref: baseline.account_ref, profile_sha256: profile,
  enrollment_id: 'invented-enrollment', source_revision: baseline.source_revision, mode: 'enabled', scan_complete: true,
  discovered: 3, pending: 0, running: 1, assessed: 2, partly_read: 0, unreadable: 0, current_publication_id: null,
};
let reportReply: () => Promise<Response>;
let modelReply: Promise<NlpDependencyStatus>;
let watches: Map<string, (status: string, value: unknown) => void>;
let bindSamples: (account: string) => void;
let restore: () => void;
beforeEach(() => {
  vi.stubGlobal('crypto', webcrypto);
  watches = new Map();
  const store = createBridgeTransportStore();
  const original = { socket: websocketService['socket'], store: websocketService['store'], session: null };
  reportReply = async () => Response.json(progress);
  modelReply = new Promise(() => {});
  bindSamples = account => {
    store.bindAccount(account);
    store.acceptSession({ creator_account_id: account, connection_id: crypto.randomUUID(),
      bridge_session_id: crypto.randomUUID(), negotiated_protocol_version: '2', server_version: 'example', binding: 'owner' });
    Object.assign(websocketService, { session: store.getState().session });
  };
  bindSamples(findingsAccount);
  const socket = {
    readyState: 1, close: vi.fn(), onmessage: null, onopen: null, onerror: null, onclose: null,
    send(text: string) {
      const { message_id, type, payload } = JSON.parse(text);
      if (!payload.active) { watches.delete(type); return; }
      let sequence = 0;
      const model = type === 'model.watch';
      const deliver = (status: string, value: unknown) => websocketService['handleRawMessage'](socket, JSON.stringify({
        type: model ? 'model.progress' : 'report.progress', message_id: crypto.randomUUID(), correlation_id: message_id,
        protocol_version: '2', payload: { creator_account_id: payload.creator_account_id, sequence: ++sequence,
          sampled_at: new Date().toISOString(), status, value },
      }));
      watches.set(type, deliver);
      if (model) void modelReply.then(value => deliver('current', value), () => deliver('error', null));
      else void reportReply().then(async response => {
        if (response.ok) deliver('current', await response.json());
        else deliver(response.status === 410 ? 'invalidated' : response.status === 404 ? 'inactive'
          : [401, 403].includes(response.status) ? 'denied' : 'error', null);
      });
    },
  };
  Object.assign(websocketService, { store, socket });
  const previous = analyticsStore.getState().publication;
  analyticsStore.setState({ publication: identity });
  const reset = setAnalyticsStoryState({ status: 'model', isRefreshing: false, message: null,
    data: { ...storyModelAnalyticsModel, accountRef: baseline.account_ref, sourceRevision: baseline.source_revision } });
  restore = () => { Object.assign(websocketService, original); reset(); analyticsStore.setState({ publication: previous }); };
});
afterEach(() => { cleanup(); restore(); vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.useRealTimers(); });

function open(status: RecurringProgress | number, view: 'card' | 'overview' = 'card', phase: ReportModelProgress['phase'] = 'ready') {
  const fetcher = vi.fn(async () => typeof status === 'number' ? new Response(null, { status }) : Response.json(status));
  reportReply = fetcher;
  vi.stubGlobal('fetch', vi.fn(async () => new Response(null, { status: 503 })));
  const client = {
    capability: vi.fn<RecurringMentionsClient['capability']>(),
    report: vi.fn<RecurringMentionsClient['report']>(async request => parseRecurringReport(reportFixture(request), request)),
    evidence: vi.fn<RecurringMentionsClient['evidence']>(async ref => findingsSource(ref)),
  } satisfies RecurringMentionsClient;
  const checkAccess = vi.fn();
  let rescope = (_scope: string) => {};
  if (view === 'overview') {
    vi.spyOn(reportHooks, 'useRecurringAccess').mockReturnValue({ account: findingsAccount, scope: 'fictional-session', client,
      access: { schema_version: 'paid-insights-pilot.v1', profile_sha256: profile, can_process: true, can_preview: false,
        can_acquire_preview: false, can_purchase: false }, checkAccess });
    modelReply = Promise.resolve({ configured: true, selected: null, failure: null,
      resume_granularity: 'verified_files_and_rehashed_prefix', acquisitions: [], available_profiles: [profile],
      profiles: [{ profile_id: 'invented', revision: '1', profile_sha256: profile, prepared: phase === 'ready', installed: phase === 'ready',
        withdrawn: false, catalogued: true, storage_state: 'installed', languages: null, tasks: null, resources: null }] });
    render(<ThemeProvider theme={theme}><MemoryRouter><ReportOverviewRow /></MemoryRouter></ThemeProvider>);
  } else {
    const card = (scope: string) => <ThemeProvider theme={theme}>
      <PaidRecurringReport account={findingsAccount} profile={profile} scope={scope} client={client}
        files={{ phase, operation: null }} checkAccess={checkAccess} />
    </ThemeProvider>;
    const { rerender } = render(card('fictional-session'));
    rescope = scope => rerender(card(scope));
  }
  return { client, fetcher, rescope };
}

// Lets a test request reads through the simulated subscription.
function captureReport() {
  const original = reportHooks.useRecurringReport;
  const hook: { value?: ReturnType<typeof original> } = {};
  vi.spyOn(reportHooks, 'useRecurringReport').mockImplementation((...args) => (hook.value = original(...args)));
  return hook;
}

// The second request starts only after the first read is applied.
async function readTwice(hook: ReturnType<typeof captureReport>, fetcher: ReturnType<typeof open>['fetcher']) {
  const calls = fetcher.mock.calls.length;
  act(() => { hook.value?.retry(); hook.value?.retry(); });
  await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(calls + 2));
}

const filePhases = ['checking', 'unavailable', 'missing', 'acquiring', 'interrupted', 'paused', 'installed', 'ready'] as const;

// Waits on real event-loop turns. Testing Library's own waits need a real setTimeout, which some tests fake.
async function until(check: () => void, limit = 3000) {
  const start = performance.now();
  for (;;) {
    try { check(); return; } catch (error) { if (performance.now() - start > limit) throw error; }
    await act(async () => { await new Promise(resolve => setImmediate(resolve)); });
  }
}

describe('saved report progress', () => {
  const pausedReport = { ...progress, mode: 'paused' as const, pending: 1, running: 0 };
  it.each(['acquiring', 'interrupted', 'paused', 'installed', 'checking'] as const)('describes the paused report requirement for %s', async phase => {
    open(pausedReport, 'card', phase);
    await screen.findByText(['installed', 'checking'].includes(phase) ? 'The report needs its files first.' : 'The report needs its download first.');
  });
  it('names the paused report in the progress heading', async () => {
    open(pausedReport);
    await until(() => expect(document.querySelector('.recurring-progress h2')?.textContent).toBe('Report paused'));
  });
  it('keeps the report pause explicit while the download is also paused', async () => {
    open(pausedReport, 'card', 'paused');
    const card = await screen.findByRole('region', { name: 'Report paused' });
    expect(within(card).getByRole('status').textContent).toBe('Report paused');
    expect(within(card).getByText('Download paused')).toBeTruthy();
    expect(card.querySelector('footer')?.textContent).toBe('');
  });
  it('names the paused report on the dashboard', async () => {
    open(pausedReport, 'overview');
    const row = await screen.findByRole('region', { name: 'Report preparation' });
    expect(within(row).getByRole('status').textContent).toBe('Report paused');
  });
  it.each([false, true])('announces the paused report with scan complete %s', async scan_complete => {
    open({ ...pausedReport, scan_complete });
    await until(() => expect(document.querySelector('.recurring-progress [role="status"]')?.textContent).toBe('Report paused'));
  });
  it.each(['missing', 'installed', 'unavailable', 'paused', 'interrupted'] as const)('leaves the waiting footer empty for %s', async phase => {
    open(progress, 'card', phase);
    await screen.findByRole('list', { name: 'Progress' });
    const footer = document.querySelector('.recurring-progress footer')!;
    expect(footer.textContent).not.toContain('This updates by itself');
    expect(footer.textContent?.trim()).toBe('');
  });
  it.each(['missing', 'ready'] as const)('leaves the waiting footer empty on uncertain access with %s files', async phase => {
    const hook = captureReport();
    open(pausedReport);
    await until(() => expect(hook.value?.current).toBeTruthy());
    const frame = reportProgressPresentation({ phase, operation: null }, hook.value!, true);
    expect(frame.footer?.title).toBe('');
  });
  it('combines completed setup and avoids an unexplained pause or estimate', async () => {
    const paused = { ...progress, mode: 'paused' as const, pending: 1, running: 0 };
    const hook = captureReport();
    open(paused);
    await until(() => expect(hook.value?.current).toBeTruthy());
    const files = { phase: 'ready' as const, operation: null };
    const observation = { ...hook.value!, minutes: 12 };
    expect(reportProgressPresentation(files, { ...observation, current: progress }).footer?.estimated).toBe(true);
    expect(reportProgressPresentation(files, observation).footer?.estimated).toBe(false);
    const steps = within(await screen.findByRole('list', { name: 'Progress' }));
    expect(steps.getAllByRole('listitem')).toHaveLength(4);
    expect(steps.getByText('Ready')).toBeTruthy();
    expect(screen.queryByText(/Processing is paused/i)).toBeNull();
    expect(screen.queryByText(/updates by itself/i)).toBeNull();
    expect(screen.getByText('See Full report processing below.')).toBeTruthy();
  });
  it.each(['paused', 'interrupted'] as const)('keeps access visible when the download is %s', async phase => {
    open(progress, 'card', phase);
    expect(await screen.findAllByText(phase === 'paused' ? 'Download paused' : 'Download interrupted')).toHaveLength(2);
    expect(screen.getByText('Full report unlocked')).toBeTruthy();
    expect(screen.queryByText('This updates by itself')).toBeNull();
  });
  it('opens a verified early quote and returns from the partial report', async () => {
    const { client, fetcher } = open(progress);
    fireEvent.click(await screen.findByRole('button', { name: /item.*2 fans/ }));
    expect(fetcher).toHaveBeenCalledOnce();
    expect((await screen.findByRole('article', { name: 'Inbound message' })).querySelector('mark')?.textContent).toBe('item');
    expect(client.evidence).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Open report so far' }));
    expect(screen.getByText('2 of 3 messages. Counts can still change.').getAttribute('role')).toBe('status');
    await screen.findByRole('button', { name: 'Show quotes for item' });
    fireEvent.click(screen.getByRole('button', { name: 'Back to progress' }));
    expect(await screen.findByRole('button', { name: /item.*2 fans/ })).toBeTruthy();
  });

  it('opens the quote of a phrase clicked in the same task its button appears', async () => {
    const { client } = open(progress);
    // The click lands after the commit that shows the button and before that commit's passive effects run.
    await waitFor(() => fireEvent.click(screen.getByRole('button', { name: /item.*2 fans/ })));
    expect(client.evidence.mock.calls[0]?.[1].aborted).toBe(false);
    expect((await screen.findByRole('article', { name: 'Inbound message' })).querySelector('mark')?.textContent).toBe('item');
    expect(client.report).toHaveBeenCalledTimes(1);
  });

  it('opens the saved report automatically after publication acknowledges matching coverage', async () => {
    const { client } = open({ ...progress, running: 0, unreadable: 1, current_publication_id: identity.publication_id });
    await screen.findByText('Your full report is ready.');
    expect(await screen.findByRole('button', { name: 'Show quotes for item' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Back to progress' })).toBeNull();
    expect(client.report).toHaveBeenCalledTimes(1);
  });

  it('opens the completed report with a saved quote after its cut', async () => {
    const { client } = open({ ...progress, discovered: 2, running: 0, current_publication_id: identity.publication_id });
    const future = new Date(Date.parse(identity.cut_at) + 60_000).toISOString();
    client.report.mockImplementation(async request => {
      const report = reportFixture(request);
      report.coverage = { ...report.coverage!, eligible_messages: 2, uncertain_messages: 0 };
      report.evidence_page.items[0].reference.sent_at = future;
      report.effective_window.end = report.requested_window.end = future;
      return parseRecurringReport(report, request);
    });
    await screen.findByText('Your full report is ready.');
    expect(await screen.findByRole('button', { name: 'Show quotes for item' })).toBeTruthy();
    expect(screen.queryByText('Waiting for the saved report')).toBeNull();
    expect(client.report).toHaveBeenCalledTimes(1);
    const page = await client.report.mock.results[0].value;
    expect(page.evidence_page.items[0].reference.sent_at).toBe(future);
    expect(page.publication.cut_at).toBe(identity.cut_at);
  });

  it('holds a terminal read until its notification is acknowledged', async () => {
    open({ ...progress, running: 0, unreadable: 1 });
    await screen.findByText('Your report opens here by itself');
    expect(screen.queryByText('Your full report is ready.')).toBeNull();
    expect(await screen.findByText('1 couldn’t be read and don’t count')).toBeTruthy();
  });

  it('keeps partially read messages in report coverage and their verified phrases available', async () => {
    const { client } = open({ ...progress, running: 0, partly_read: 1, current_publication_id: identity.publication_id });
    client.report.mockImplementation(async request => {
      const result = reportFixture(request);
      result.coverage = { ...result.coverage!, partial_messages: 1, uncertain_messages: 0 };
      return parseRecurringReport(result, request);
    });
    await screen.findByText('Your full report is ready.');
    expect(await screen.findByRole('button', { name: 'Show quotes for item' })).toBeTruthy();
  });

  it('shows published phrases when the scan has a newer source revision', async () => {
    const { client } = open({ ...progress, source_revision: baseline.source_revision + 1 });
    await screen.findByText('2 of 3 messages');
    expect(await screen.findByRole('button', { name: /item.*2 fans/ })).toBeTruthy();
    expect(client.report).toHaveBeenCalled();
    expect(screen.queryByText('Your full report is ready.')).toBeNull();
  });

  it('links Overview to live progress without reading a report page during processing', async () => {
    const { client } = open(progress, 'overview');
    await screen.findByText('Reading each message · 2 of 3');
    expect(screen.getByRole('link', { name: 'View progress' }).getAttribute('href')).toBe('/analytics#recurring-report');
    expect(client.report).not.toHaveBeenCalled();
  });

  it('offers Open report in Overview once the matching publication is available', async () => {
    const { client } = open({ ...progress, running: 0, unreadable: 1, current_publication_id: identity.publication_id }, 'overview');
    expect((await screen.findByRole('link', { name: 'Open report' })).getAttribute('href')).toBe('/analytics#recurring-report');
    expect(screen.queryByText(/of 3 messages read/)).toBeNull();
    expect(screen.getByText('3 messages in total')).toBeTruthy();
    expect(screen.getByText('Full report ready')).toBeTruthy();
    expect(client.report).toHaveBeenCalledTimes(1);
  });

  it('reports reading during discovery without claiming a final total', async () => {
    open({ ...progress, scan_complete: false });
    await screen.findByText('2 read so far');
    expect(screen.getByText('3 found so far')).toBeTruthy();
    expect(screen.queryByRole('progressbar')).toBeNull();
  });

  it('rejects counters from the wrong account, profile, or publication', () => {
    expect(() => parseRecurringProgress(progress, 'unrelated', profile)).toThrow();
    expect(() => parseRecurringProgress(progress, progress.account_ref, 'unrelated')).toThrow();
    expect(() => parseRecurringProgress({ ...progress, current_publication_id: 'invalid' }, progress.account_ref, profile)).toThrow();
    expect(() => parseRecurringProgress({ ...progress, discovered: 1 }, progress.account_ref, profile)).toThrow();
  });

  it('does not open a quote when a saved source changes', async () => {
    const { client } = open(progress);
    client.evidence.mockImplementation(async ref => findingsSource(ref, { direction: 'outbound' }));
    fireEvent.click(await screen.findByRole('button', { name: /item.*2 fans/ }));
    await waitFor(() => expect(screen.getByRole('alert').textContent).toMatch(/couldn’t open this message/));
    expect(screen.queryByRole('article', { name: 'Inbound message' })).toBeNull();
  });

  it.each(filePhases.flatMap(phase => [[phase, 404], [phase, 503]] as const))(
    'shows the saved report while the analysis files are %s and progress reads %i', async (phase, status) => {
      vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
      const { fetcher } = open(status, 'card', phase);
      await until(() => expect(fetcher).toHaveBeenCalledOnce());
      await until(() => expect(screen.getByRole('region', { name: 'Saved recurring mentions' })).toBeTruthy());
    });

  it('shows current progress instead of the saved report before the analysis files are ready', async () => {
    open(progress, 'card', 'installed');
    expect(await screen.findByRole('button', { name: /item.*2 fans/ })).toBeTruthy();
    expect(within(screen.getByRole('list', { name: 'Progress' })).getByText('Set up your report')).toBeTruthy();
    expect(screen.queryByRole('region', { name: 'Saved recurring mentions' })).toBeNull();
  });

  it('does not claim progress without an enabled or paused enrollment', async () => {
    open(404);
    expect(await screen.findByRole('region', { name: 'Saved recurring mentions' })).toBeTruthy();
    expect(screen.queryByRole('region', { name: 'Making your full report' })).toBeNull();
    expect(screen.queryByText('This updates by itself')).toBeNull();
  });

  it.each(['ready', 'missing'] as const)('omits the Overview row without an enabled or paused enrollment when the files are %s', async phase => {
    const hook = captureReport();
    open(404, 'overview', phase);
    await waitFor(() => expect(hook.value).toBeDefined());
    await waitFor(() => expect(screen.queryByRole('region', { name: 'Report preparation' })).toBeNull());
    await waitFor(() => expect(hook.value?.kind).toBe('inactive'));
    expect(screen.queryByRole('region', { name: 'Report preparation' })).toBeNull();
  });

  it('shows the Overview row for an enrollment before the analysis files are ready', async () => {
    open(progress, 'overview', 'missing');
    expect(await screen.findByText('Get the analysis files')).toBeTruthy();
    expect(screen.getByText('Making your full report')).toBeTruthy();
  });

  it.each(['card', 'overview'] as const)('keeps verified progress and the open report in the %s through failed reads', async view => {
    const hook = captureReport();
    const { fetcher } = open({ ...progress, running: 0, unreadable: 1, current_publication_id: identity.publication_id }, view);
    const ready = view === 'card' ? 'Your full report is ready.' : 'Full report ready';
    await screen.findByText(ready);
    if (view === 'card') {
      fireEvent.click(await screen.findByRole('button', { name: 'Show quotes for item' }));
      await screen.findByRole('region', { name: 'Quotes for item' });
    }
    fetcher.mockImplementation(async () => new Response(null, { status: 503 }));
    await readTwice(hook, fetcher);
    expect(screen.getByText(ready)).toBeTruthy();
    expect(screen.queryAllByText('Couldn’t check progress. The app keeps trying.')).toHaveLength(0);
    expect(screen.queryAllByText('Making your full report')).toHaveLength(0);
    if (view === 'card') expect(screen.getByRole('region', { name: 'Quotes for item' })).toBeTruthy();
  });

  it('shows the error state when no progress was verified for the current scope', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    const hook = captureReport();
    const { fetcher, rescope } = open(progress);
    await until(() => screen.getByText('2 of 3 messages'));
    fetcher.mockImplementation(async () => new Response(null, { status: 503 }));
    rescope('another-session');
    await until(() => expect(fetcher).toHaveBeenCalledTimes(2));
    await until(() => expect(screen.getAllByText('Couldn’t check progress. The app keeps trying.')).toHaveLength(1));
    expect(hook.value?.current).toBeNull();
    expect(screen.queryByRole('button', { name: 'Check again' })).toBeNull();
  });

  it('counts the messages read so far in the partial report during discovery', async () => {
    open({ ...progress, scan_complete: false });
    fireEvent.click(await screen.findByRole('button', { name: 'Open report so far' }));
    expect(screen.getByText('2 messages read so far. Counts can still change.').getAttribute('role')).toBe('status');
  });
});

describe('measured reading time', () => {
  function sample(assessed: number, discovered = 2000) {
    return { ...progress, assessed, discovered, pending: discovered - assessed - 1 };
  }
  it('requires 15 minutes of recent completions and drops the estimate after sleep or a changed source', () => {
    const rate = new ReadingRate();
    // Thirty seconds between observations; the worker completes twenty messages per observation.
    for (let i = 0; i < 30; i++) expect(rate.observe(sample(i * 20), i * 30_000).minutes).toBeNull();
    expect(rate.observe(sample(600), 900_000).minutes).toBe(35);
    expect(rate.observe(sample(610), 990_000)).toEqual({ minutes: null, lostEstimate: true });
    expect(rate.observe({ ...sample(620), source_revision: 99 }, 1_020_000)).toEqual({ minutes: null, lostEstimate: false });
  });

  it('keeps the measurement and a withdrawn estimate across a failed read', () => {
    const rate = new ReadingRate();
    for (let i = 0; i < 30; i++) rate.observe(sample(i * 20), i * 30_000);
    expect(rate.observe(sample(600), 900_000).minutes).toBe(35);
    expect(rate.observe(null, 930_000)).toEqual({ minutes: null, lostEstimate: true });
    expect(rate.observe(sample(620), 960_000).minutes).toBe(36);
    expect(rate.observe(sample(630), 1_050_000)).toEqual({ minutes: null, lostEstimate: true });
    expect(rate.observe(null, 1_080_000)).toEqual({ minutes: null, lostEstimate: true });
    expect(rate.observe(sample(640), 1_110_000)).toEqual({ minutes: null, lostEstimate: true });
  });

  it('does not start an estimate when fewer than 500 messages remain or when the run is paused', () => {
    const rate = new ReadingRate();
    for (let i = 0; i <= 30; i++) expect(rate.observe(sample(i * 20, 1000), i * 30_000).minutes).toBeNull();
    expect(rate.observe({ ...sample(620), mode: 'paused' }, 930_000).minutes).toBeNull();
  });
});

const done: RecurringProgress = { ...progress, running: 0, unreadable: 1, current_publication_id: identity.publication_id };
// One more message arrives, and reading it completes the report again.
const restarted: RecurringProgress = { ...done, current_publication_id: null, scan_complete: false, discovered: 4, pending: 1 };
const finished: RecurringProgress = { ...done, discovered: 4, assessed: 3, current_publication_id: later.publication_id };

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(settle => { resolve = settle; });
  return { promise, resolve };
}

// A page that covers `finished`, optionally from a later snapshot with another phrase.
function finishedReport(request: RecurringReportRequest, phrase = 'item') {
  const result = reportFixture(request);
  result.coverage = { ...result.coverage!, eligible_messages: 4, complete_messages: 3 };
  if (phrase !== 'item') {
    const id = 7;
    result.row_page.items = result.row_page.items.map(row => ({ ...row, subject_id: id, literal_key: phrase }));
    result.evidence_page.items = result.evidence_page.items.map((item, index) => ({ ...item, subject_id: id, literal_key: phrase,
      reference: { ...item.reference, message_ref: 'm1:' + String(index + 1).repeat(64) } }));
  }
  return parseRecurringReport(result, request);
}

async function openFullReport() {
  const hook = captureReport();
  const opened = open(done);
  await screen.findByText('Your full report is ready.');
  await screen.findByRole('button', { name: 'Show quotes for item' });
  const read = (next: RecurringProgress) => {
    opened.fetcher.mockImplementation(async () => Response.json(next));
    act(() => hook.value?.retry());
  };
  return { ...opened, hook, read, region: screen.getByRole('region', { name: 'Saved recurring mentions' }) };
}

describe('an opened full report', () => {
  it('keeps earlier rows while a new baseline is read', async () => {
    const x = await openFullReport();
    const page = deferred<void>();
    x.client.report.mockImplementation(async request => { await page.promise; return finishedReport(request, 'gift'); });
    const next = { ...later, source_revision: baseline.source_revision + 1 };
    x.fetcher.mockImplementation(async () => Response.json({ ...restarted, source_revision: next.source_revision }));
    const reads = x.fetcher.mock.calls.length;
    act(() => analyticsStore.setState({ publication: next }));
    expect(screen.getByText('item')).toBeTruthy();
    // The new publication wakes a progress read.
    await waitFor(() => expect(x.fetcher.mock.calls.length).toBeGreaterThan(reads));
    expect(await screen.findByText('2 messages read so far. Counts can still change.')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Back to progress' })).toBeTruthy();
    expect(screen.queryByRole('region', { name: 'Making your full report' })).toBeNull();
    expect(screen.getByRole('region', { name: 'Saved recurring mentions' })).toBe(x.region);
    await waitFor(() => expect(x.client.report).toHaveBeenCalledWith(expect.objectContaining({
      baseline: expect.objectContaining({ publication_id: next.publication_id }) }), expect.anything()));
    expect(screen.getByText('item')).toBeTruthy();
    x.fetcher.mockImplementation(async () => Response.json({ ...finished, source_revision: next.source_revision }));
    await act(async () => { page.resolve(); x.hook.value?.retry(); });
    expect(await screen.findByText('Your full report is ready.')).toBeTruthy();
    expect(await screen.findByRole('button', { name: 'Show quotes for gift' })).toBeTruthy();
    expect(screen.getByRole('region', { name: 'Saved recurring mentions' })).toBe(x.region);
    expect(screen.queryByText('item')).toBeNull();
  });

  it('stays open while new messages are read for the same baseline', async () => {
    const x = await openFullReport();
    x.read(restarted);
    expect(await screen.findByText('2 messages read so far. Counts can still change.')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Back to progress' })).toBeTruthy();
    expect(screen.queryByRole('region', { name: 'Making your full report' })).toBeNull();
    expect(screen.getByRole('region', { name: 'Saved recurring mentions' })).toBe(x.region);
    // The snapshot hasn't changed, so its rows stay readable.
    expect(screen.getByRole('button', { name: 'Show quotes for item' })).toBeTruthy();
    x.client.report.mockImplementation(async request => finishedReport(request));
    act(() => analyticsStore.setState({ publication: later }));
    x.read(finished);
    expect(await screen.findByText('Your full report is ready.')).toBeTruthy();
    expect(await screen.findByRole('button', { name: 'Show quotes for item' })).toBeTruthy();
    expect(screen.getByRole('region', { name: 'Saved recurring mentions' })).toBe(x.region);
  });

  it('returns from a held report to progress and opens the report again at the next completion', async () => {
    const x = await openFullReport();
    x.read(restarted);
    fireEvent.click(await screen.findByRole('button', { name: 'Back to progress' }));
    expect(await screen.findByRole('region', { name: 'Making your full report' })).toBeTruthy();
    expect(screen.queryByRole('region', { name: 'Saved recurring mentions' })).toBeNull();
    x.client.report.mockImplementation(async request => finishedReport(request));
    act(() => analyticsStore.setState({ publication: later }));
    x.read(finished);
    expect(await screen.findByText('Your full report is ready.')).toBeTruthy();
    expect(screen.queryByRole('region', { name: 'Making your full report' })).toBeNull();
    expect(await screen.findByRole('button', { name: 'Show quotes for item' })).toBeTruthy();
  });

  it('does not hold the report open for a different enrollment', async () => {
    const x = await openFullReport();
    x.read({ ...restarted, enrollment_id: 'replacement-enrollment' });
    expect(await screen.findByRole('region', { name: 'Making your full report' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Back to progress' })).toBeNull();
    expect(screen.queryByText('2 messages read so far. Counts can still change.')).toBeNull();
    expect(screen.queryByRole('region', { name: 'Saved recurring mentions' })).toBeNull();
  });
});

describe('an early quote', () => {
  type Client = ReturnType<typeof open>['client'];
  // The first evidence page can contain references only for other phrases.
  function omitReference(client: Client) {
    client.report.mockImplementationOnce(async request => {
      const report = reportFixture(request);
      for (const item of report.evidence_page.items) item.subject_id = 7;
      return parseRecurringReport(report, request);
    });
  }
  // A new publication replaces the saved report. The next page comes from a later snapshot once `page` resolves.
  function changeSnapshot(client: Client, page: Promise<void> = Promise.resolve()) {
    client.report.mockImplementation(async request => { await page; return finishedReport(request, 'gift'); });
    act(() => analyticsStore.setState({ publication: later }));
  }

  it('fetches a pinned phrase page only when the displayed page lacks its reference', async () => {
    const { client } = open(progress);
    omitReference(client);
    fireEvent.click(await screen.findByRole('button', { name: /item.*2 fans/ }));
    expect((await screen.findByRole('article', { name: 'Inbound message' })).querySelector('mark')?.textContent).toBe('item');
    expect(client.report).toHaveBeenCalledTimes(2);
    expect(client.report.mock.calls[1][0]).toMatchObject({ subjectId, normalization, baseline: { publication_id: identity.publication_id } });
    expect(client.evidence).toHaveBeenCalledTimes(1);
  });

  it('keeps an open quote until the visible rows change', async () => {
    const { client } = open(progress);
    fireEvent.click(await screen.findByRole('button', { name: /item.*2 fans/ }));
    await screen.findByRole('article', { name: 'Inbound message' });
    expect(document.body.textContent).toContain(findingsSourceText.replace('<img>', ''));
    const page = deferred<void>();
    changeSnapshot(client, page.promise);
    await waitFor(() => expect(client.report).toHaveBeenCalledWith(
      expect.objectContaining({ baseline: expect.objectContaining({ publication_id: later.publication_id }) }), expect.anything()));
    expect(screen.getByRole('article', { name: 'Inbound message' }).textContent).toContain(findingsSourceText.replace('<img>', ''));
    await act(async () => { page.resolve(); });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    // Found by its text, because an open dialog would hide the phrase button from role queries.
    expect(await screen.findByText('“gift”')).toBeTruthy();
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(document.body.textContent).not.toContain(findingsSourceText.replace('<img>', ''));
  });

  it('cancels a pending quote only when the visible rows change', async () => {
    const { client } = open(progress);
    const answer = deferred<void>();
    client.evidence.mockImplementationOnce(async ref => { await answer.promise; return findingsSource(ref); });
    fireEvent.click(await screen.findByRole('button', { name: /item.*2 fans/ }));
    expect(screen.getByRole('dialog')).toBeTruthy();
    const signal = client.evidence.mock.calls[0][1];
    expect(signal.aborted).toBe(false);
    const page = deferred<void>();
    changeSnapshot(client, page.promise);
    expect(signal.aborted).toBe(false);
    await act(async () => { page.resolve(); });
    await waitFor(() => expect(signal.aborted).toBe(true));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await act(async () => { answer.resolve(); });
    await waitFor(() => expect(client.evidence).toHaveBeenCalledTimes(1));
    await settle();
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('aborts pending evidence when publication eligibility is lost', async () => {
    const { client } = open(progress);
    const reply = deferred<void>();
    client.evidence.mockImplementationOnce(async ref => { await reply.promise; return findingsSource(ref); });
    fireEvent.click(await screen.findByRole('button', { name: /item.*2 fans/ }));
    const signal = client.evidence.mock.calls[0][1];
    act(() => analyticsStore.setState({ publication: null, publicationStatus: 'pending' }));
    expect(signal.aborted).toBe(true);
    await act(async () => { reply.resolve(); });
    expect(document.body.textContent).not.toContain(findingsSourceText.replace('<img>', ''));
    expect(screen.queryByText('“item”')).toBeNull();
  });

  it('cancels a pending phrase page on unmount before requesting the source', async () => {
    const { client } = open(progress);
    omitReference(client);
    const button = await screen.findByRole('button', { name: /item.*2 fans/ });
    const answer = deferred<void>();
    client.report.mockImplementationOnce(async request => {
      await answer.promise;
      return parseRecurringReport(reportFixture(request), request);
    });
    fireEvent.click(button);
    const signal = client.report.mock.calls[1][1];
    expect(signal.aborted).toBe(false);
    cleanup();
    expect(signal.aborted).toBe(true);
    await act(async () => { answer.resolve(); });
    expect(client.evidence).not.toHaveBeenCalled();
  });
});

const filesReady = (sha: string): NlpDependencyStatus => ({ configured: true, selected: null, failure: null,
  resume_granularity: 'verified_files_and_rehashed_prefix', acquisitions: [], available_profiles: [sha],
  profiles: [{ profile_id: 'profile.synthetic', revision: '1', profile_sha256: sha, prepared: true, installed: true, withdrawn: false,
    catalogued: true, storage_state: 'installed', languages: ['en'], tasks: ['concept_mentions'], resources: null }] });

// Mounts the analytics view on the Recurring mentions tab, the way the Overview link opens it.
function workspace(reply: () => Response | Promise<Response>,
  { canProcess = true, account = findingsAccount, sha = profile, files = Promise.resolve(filesReady(sha)) } = {}) {
  bindSamples(account);
  const fetcher = vi.fn(async () => reply());
  reportReply = fetcher;
  vi.stubGlobal('fetch', vi.fn(async () => new Response(null, { status: 503 })));
  const client = {
    capability: vi.fn<RecurringMentionsClient['capability']>(),
    report: vi.fn<RecurringMentionsClient['report']>(async request => parseRecurringReport(reportFixture(request), request)),
    evidence: vi.fn<RecurringMentionsClient['evidence']>(async ref => findingsSource(ref)),
  } satisfies RecurringMentionsClient;
  vi.spyOn(reportHooks, 'useRecurringAccess').mockReturnValue({ account, scope: 'fictional-session', client, checkAccess: vi.fn(),
    access: { schema_version: 'paid-insights-pilot.v1', profile_sha256: sha, can_process: canProcess, can_preview: false,
      can_acquire_preview: false, can_purchase: false } });
  modelReply = files;
  // The analysis files are read for the bound account, so the card can show progress and its errors.
  if (bridgeTransportStore.getState().creatorAccountId !== account) bridgeTransportStore.bindAccount(account);
  window.history.replaceState(null, '', '/analytics#recurring-report');
  render(<ThemeProvider theme={theme}><AnalyticsView /></ThemeProvider>);
  return { fetcher, reads: () => fetcher.mock.calls.length,
    root: () => screen.getByRole('tabpanel').firstElementChild as HTMLElement };
}
const controls = () => screen.queryByRole('region', { name: 'Download for your report' });

// Lets queued work finish without moving fake timers.
async function settle() {
  for (let turn = 0; turn < 20; turn++) await act(async () => { await new Promise(resolve => setImmediate(resolve)); });
}

// A connected account that isn't enrolled yet. Enabling it makes progress readable.
async function enrollable() {
  const account = 'example-account', sha = viewExample.profile.profile_sha256;
  const accountRef = await expectedAccountRef(account);
  setAnalyticsStoryState({ status: 'model', isRefreshing: false, message: null, data: { ...storyModelAnalyticsModel, accountRef,
    sourceRevision: baseline.source_revision } });
  analyticsStore.setState({ publication: { ...identity, account_ref: accountRef, profile_sha256: 'sha256:' + sha } });
  bridgeTransportStore.bindAccount(account);
  bridgeTransportStore.acceptSession({ connection_id: '10000000-0000-4000-8000-000000000001',
    bridge_session_id: '20000000-0000-4000-8000-000000000001', creator_account_id: account,
    negotiated_protocol_version: '2', server_version: 'example' });
  useUserStore.getState().actions.setUserRole('creator-ceo');
  let view = parseEnrollmentView({ current: { ...viewExample.current, enrollment_id: null, mode_version: 0, state: 'retired',
    capsule_available: false }, profile: null }, account);
  const journal = new Map<string, ClientIntentRecord>();
  vi.spyOn(textAnalysisApi, 'current').mockImplementation(async () => structuredClone(view));
  vi.spyOn(textAnalysisApi, 'command').mockImplementation(async body => {
    view = parseEnrollmentView(viewExample, account);
    return parseEnrollmentCommandResult({ ...structuredClone(resultExample), receipt: { ...resultExample.receipt,
      command_key: body.command_key, meaning_sha256: await textAnalysisDigest(body) } }, body.command_key);
  });
  vi.spyOn(textAnalysisApi, 'commandReceipt').mockResolvedValue(null);
  vi.spyOn(textAnalysisApi, 'outcome').mockResolvedValue(null);
  vi.spyOn(textAnalysisApi, 'savedList').mockResolvedValue({ items: [], next_after: null });
  vi.spyOn(textAnalysisApi, 'retainedList').mockResolvedValue({ items: [], next_after: null });
  vi.spyOn(textAnalysisApi, 'retain').mockImplementation(async intent => {
    const record: ClientIntentRecord = { ...intent, schema_version: 'text-analysis-client-intent-record.v1',
      body_sha256: await textAnalysisDigest(intent.body), retained_at: '2026-10-25T00:00:00Z' };
    journal.set(`${intent.kind}:${intent.key}`, record);
    return record;
  });
  vi.spyOn(textAnalysisApi, 'retained').mockImplementation(async (kind, key) => journal.get(`${kind}:${key}`) ?? null);
  const x = workspace(() => view.current.enrollment_id ? Response.json({ ...progress, account_ref: accountRef, profile_sha256: sha })
    : new Response(null, { status: 404 }), { account, sha });
  await until(() => screen.getByText('Off'));
  await until(() => expect(x.reads()).toBe(1));
  return x;
}
// The progress card is in the document, shown or not. A hidden element has no accessible name.
const card = () => screen.queryByText('Making your full report');

describe('recurring mentions workspace', () => {
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    window.history.replaceState(null, '', '/');
    bridgeTransportStore.reset();
    useUserStore.setState({ role: null, roleResolved: false });
  });

  it('offers Resume as the primary action for the matching paused download', async () => {
    const files = filesReady(profile);
    const paused = { id: 'a'.repeat(32), kind: 'acquire', state: 'paused', verified_files: 1,
      saved_bytes: 250_000_000, total_bytes: 2_000_000_000, profile_id: 'sample', profile_sha256: profile,
      revision: '1', in_flight: false, resume_granularity: files.resume_granularity };
    files.acquisitions = [paused];
    const command = vi.spyOn(nlpDependenciesApi, 'command').mockResolvedValue({ operation: null, status: files });
    workspace(() => Response.json(progress), { files: Promise.resolve(files) });
    const card = await screen.findByRole('region', { name: 'Download paused' });
    const filesPanel = await screen.findByRole('region', { name: 'Download for your report' });
    const resume = await within(filesPanel).findByRole('button', { name: 'Resume' });
    expect(within(card).getByText('250 MB of 2 GB saved')).toBeTruthy();
    expect(within(filesPanel).queryByRole('button', { name: 'Cancel download' })).toBeNull();
    const live = Array.from(document.querySelectorAll('[role="status"], [aria-live="polite"]')).filter(node => node.textContent?.includes('Download paused'));
    expect(live).toHaveLength(1);
    expect(screen.getByText('Download paused.')).toBeTruthy();
    expect(within(card).queryByText('This updates by itself')).toBeNull();
    fireEvent.click(resume);
    expect(command).toHaveBeenCalledWith({ action: 'resume', operation_id: paused.id }, expect.any(AbortSignal));
  });

  it('moves focus out of setup and removes paused download instructions when access becomes uncertain', async () => {
    const files = filesReady(profile);
    const paused = { id: 'a'.repeat(32), kind: 'acquire', state: 'paused', verified_files: 1,
      saved_bytes: 250_000_000, total_bytes: 2_000_000_000, profile_id: 'sample', profile_sha256: profile,
      revision: '1', in_flight: false, resume_granularity: files.resume_granularity };
    files.acquisitions = [paused];
    workspace(() => Response.json(progress), { files: Promise.resolve(files) });
    const resume = await screen.findByRole('button', { name: 'Resume' });
    resume.focus();
    expect(document.activeElement).toBe(resume);
    const access = vi.mocked(reportHooks.useRecurringAccess);
    access.mockReturnValue({ ...access.mock.results[0].value, uncertain: true });
    act(() => { analyticsStore.setState(({ state }) => ({ state: { ...state } })); });
    await screen.findByText('Waiting for report access…');
    expect(screen.queryByRole('button', { name: 'Resume' })).toBeNull();
    expect(document.querySelector('.recurring-progress footer')?.textContent).toBe('');
    expect(document.activeElement).toBe(screen.getByRole('tab', { name: 'Recurring mentions' }));
  });

  it.each([401, 403, 503])('handles %i during report access recovery', async status => {
    bridgeTransportStore.bindAccount(findingsAccount);
    bridgeTransportStore.acceptSession({ creator_account_id: findingsAccount, connection_id: 'sample',
      bridge_session_id: 'session', negotiated_protocol_version: '2', server_version: 'example' });
    useUserStore.getState().actions.setUserRole('creator-ceo');
    const capability = { schema_version: 'paid-insights-pilot.v1', profile_sha256: profile, can_process: true,
      can_preview: false, can_acquire_preview: false, can_purchase: false };
    let failed = status === 503;
    vi.stubGlobal('fetch', vi.fn(async input => {
      if (String(input).endsWith('/paid-insights')) return failed ? new Response(null, { status }) : Response.json(capability);
      return new Response(null, { status: 404 });
    }));
    window.history.replaceState(null, '', '/analytics#recurring-report');
    render(<ThemeProvider theme={theme}><AnalyticsView /></ThemeProvider>);
    const tab = await screen.findByRole('tab', { name: 'Recurring mentions', selected: true });
    if (failed) {
      expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
      expect(screen.getByText('Waiting for report access…')).toBeTruthy();
      tab.focus();
      failed = false;
      fireEvent.focus(window);
      await until(() => expect(screen.queryByText('Waiting for report access…')).toBeNull());
      expect(document.activeElement).toBe(tab);
    } else {
      failed = true;
      fireEvent.focus(window);
      await settle();
      expect(screen.getByRole('tab', { name: 'Recurring mentions', selected: true })).toHaveProperty('disabled', false);
      expect(screen.queryByText('Try again')).toBeNull();
      expect(screen.getByText('Reports aren’t enabled for this account on this computer.')).toBeTruthy();
    }
  });

  it('keeps the open paid report and focus through an uncertain access check until retry', async () => {
    bridgeTransportStore.bindAccount(findingsAccount);
    bridgeTransportStore.acceptSession({ creator_account_id: findingsAccount, connection_id: 'sample',
      bridge_session_id: 'session', negotiated_protocol_version: '2', server_version: 'example' });
    useUserStore.getState().actions.setUserRole('creator-ceo');
    const capability = { schema_version: 'paid-insights-pilot.v1', profile_sha256: profile, can_process: true,
      can_preview: false, can_acquire_preview: false, can_purchase: false };
    let checks = 0;
    vi.stubGlobal('fetch', vi.fn<typeof fetch>(async input => {
      if (String(input).endsWith('/paid-insights')) {
        checks++;
        if (checks === 2) throw new Error('Temporary interruption');
        return Response.json({ ...capability, can_process: checks < 4 });
      }
      if (String(input).includes('row_limit=')) return Response.json(reportFixture({ baseline, subjectId: null,
        normalization: null, rowCursor: null, evidenceCursor: null, limit: 20 }));
      return new Response(null, { status: 404 });
    }));
    window.history.replaceState(null, '', '/analytics#recurring-report');
    render(<ThemeProvider theme={theme}><AnalyticsView /></ThemeProvider>);
    await until(() => expect(screen.getByRole('button', { name: 'Open report so far' })).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: 'Open report so far' }));
    const saved = await screen.findByRole('button', { name: 'Show quotes for item' });
    saved.focus();
    fireEvent.focus(window);
    await until(() => expect(checks).toBe(2));
    await settle();
    expect(saved.isConnected).toBe(true);
    expect(document.activeElement).toBe(saved);
    expect(controls()).toBeNull();
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
    fireEvent.focus(window);
    await until(() => expect(controls()).toBeTruthy());
    expect(saved.isConnected).toBe(true);
    fireEvent.focus(window);
    await until(() => expect(saved.isConnected).toBe(false));
    expect(checks).toBe(4);
  });

  it('keeps overview actions closed on an unknown access check', async () => {
    bridgeTransportStore.bindAccount(findingsAccount);
    bridgeTransportStore.acceptSession({ creator_account_id: findingsAccount, connection_id: 'sample',
      bridge_session_id: 'session', negotiated_protocol_version: '2', server_version: 'example' });
    useUserStore.getState().actions.setUserRole('creator-ceo');
    const fetcher = vi.fn(async () => new Response(null, { status: 503 }));
    vi.stubGlobal('fetch', fetcher);
    render(<ThemeProvider theme={theme}><MemoryRouter><ReportOverviewRow /></MemoryRouter></ThemeProvider>);
    await settle();
    expect(screen.queryByText(/check report access/)).toBeNull();
    expect(screen.queryByRole('link')).toBeNull();
    expect(fetcher).toHaveBeenCalledOnce();
  });

  it('checks a report again on a change notice and ignores it after unmount', async () => {
    bridgeTransportStore.bindAccount(findingsAccount);
    bridgeTransportStore.acceptSession({ creator_account_id: findingsAccount, connection_id: 'sample',
      bridge_session_id: 'session', negotiated_protocol_version: '2', server_version: 'example' });
    useUserStore.getState().actions.setUserRole('creator-ceo');
    const channels: { onmessage?: () => void }[] = [];
    const close = vi.fn();
    vi.stubGlobal('BroadcastChannel', class {
      onmessage?: () => void;
      constructor() { channels.push(this); }
      close = close;
    });
    let grant = false;
    const fetcher = vi.fn(async () => grant ? Response.json({ schema_version: 'paid-insights-pilot.v1', profile_sha256: profile,
      can_process: true, can_preview: false, can_acquire_preview: false, can_purchase: false }) : new Response(null, { status: 404 }));
    vi.stubGlobal('fetch', fetcher);
    function Reader() {
      const current = reportHooks.useRecurringAccess();
      return <output>{current.access ? 'yes' : 'no'}</output>;
    }
    const view = render(<Reader />);
    await settle();
    expect(fetcher).toHaveBeenCalledOnce();
    grant = true;
    act(() => channels[0].onmessage?.());
    await until(() => expect(screen.getByText('yes')).toBeTruthy());
    view.unmount();
    expect(close).toHaveBeenCalledOnce();
    act(() => channels[0].onmessage?.());
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it('shares one access check and hears of changes, also of one while the connection was lost', async () => {
    const connect = () => bridgeTransportStore.acceptSession({ creator_account_id: findingsAccount, connection_id: 'sample',
      bridge_session_id: 'session', binding: 'workspace', negotiated_protocol_version: '2', server_version: 'example' });
    const say = (text_analysis: string) => act(() => bridgeTransportStore.setSystem({ creator_account_id: findingsAccount,
      processing_mode: 'realtime', readiness: 'ready', updated_at: new Date().toISOString(), detail: null,
      storage: { history: 'one', vault: null, text_analysis } }));
    bridgeTransportStore.bindAccount(findingsAccount);
    connect();
    say('one');
    useUserStore.getState().actions.setUserRole('creator-ceo');
    const capability = { schema_version: 'paid-insights-pilot.v1', profile_sha256: profile, can_process: true,
      can_preview: false, can_acquire_preview: false, can_purchase: false };
    let grant = false;
    const fetcher = vi.fn(async () => grant ? Response.json(capability) : new Response(null, { status: 404 }));
    vi.stubGlobal('fetch', fetcher);
    function Access() {
      const current = reportHooks.useRecurringAccess();
      return <output>{current.access ? 'yes' : 'no'}</output>;
    }
    const view = render(<><Access /><Access /></>);
    await settle();
    expect(fetcher).toHaveBeenCalledOnce();
    grant = true;
    fireEvent.focus(window);
    await until(() => expect(screen.getAllByText('yes')).toHaveLength(2));
    expect(fetcher).toHaveBeenCalledTimes(2);
    for (let n = 0; n < 3; n++) say('one');
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(2);
    grant = false;
    say('two');
    await until(() => expect(screen.getAllByText('no')).toHaveLength(2));
    expect(fetcher).toHaveBeenCalledTimes(3);
    act(() => bridgeTransportStore.markDisconnected(true));
    grant = true;
    act(connect);
    await until(() => expect(screen.getAllByText('yes')).toHaveLength(2));
    expect(fetcher).toHaveBeenCalledTimes(4);
    view.unmount();
    fireEvent.focus(window);
    expect(fetcher).toHaveBeenCalledTimes(4);
  });

  it('reads report access again on return and stops listening on unmount', async () => {
    bridgeTransportStore.bindAccount(findingsAccount);
    bridgeTransportStore.acceptSession({ creator_account_id: findingsAccount, connection_id: 'sample',
      bridge_session_id: 'session', negotiated_protocol_version: '2', server_version: 'example' });
    useUserStore.getState().actions.setUserRole('creator-ceo');
    const fetcher = vi.fn(async () => new Response(null, { status: 404 }));
    vi.stubGlobal('fetch', fetcher);
    function Access() {
      reportHooks.useRecurringAccess();
      return null;
    }
    const removeFocus = vi.spyOn(window, 'removeEventListener');
    const removeVisibility = vi.spyOn(document, 'removeEventListener');
    const register = vi.spyOn(window, 'addEventListener');
    const view = render(<Access />);
    const listener = register.mock.calls.find(([type]) => type === 'focus')![1];
    await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(1));
    fireEvent.focus(window);
    await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(2));
    view.unmount();
    expect(removeFocus).toHaveBeenCalledWith('focus', listener);
    expect(removeVisibility).toHaveBeenCalledWith('visibilitychange', listener);
    fireEvent.focus(window);
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it('stays hidden while the first progress read is pending', async () => {
    const x = workspace(() => new Promise<Response>(() => {}));
    await waitFor(() => expect(x.reads()).toBe(1));
    expect(screen.getByRole('tab', { name: 'Recurring mentions' }).getAttribute('aria-selected')).toBe('true');
    expect(x.root().contains(screen.getByText('Download for your report'))).toBe(true);
    expect(controls()).toBeNull();
    expect(getComputedStyle(x.root()).visibility).toBe('hidden');
  });

  it('keeps its status lines hidden while the first progress read is pending', async () => {
    const read = deferred<Response>();
    const x = workspace(() => read.promise, { files: new Promise<NlpDependencyStatus>(() => {}) });
    await waitFor(() => expect(x.reads()).toBe(1));
    // The dependency and processing status lines each render a details button.
    expect(within(x.root()).getAllByText('Show details')).toHaveLength(2);
    expect(within(x.root()).queryAllByRole('button')).toHaveLength(0);
    const visible = Array.from(x.root().querySelectorAll('*')).filter(element => getComputedStyle(element).visibility === 'visible');
    expect(visible.map(element => element.textContent)).toEqual([]);
    await act(async () => read.resolve(Response.json(progress)));
    await waitFor(() => expect(controls()).toBeTruthy());
    expect(within(x.root()).getAllByRole('button', { name: 'Show details' })).not.toHaveLength(0);
  });

  it('shows the progress card and the controls in the same update', async () => {
    const read = deferred<Response>();
    const x = workspace(() => read.promise);
    await waitFor(() => expect(x.reads()).toBe(1));
    expect(controls()).toBeNull();
    await act(async () => read.resolve(Response.json(progress)));
    await waitFor(() => expect(controls()).toBeTruthy());
    expect(screen.getByRole('region', { name: 'Making your full report' })).toBeTruthy();
    expect(getComputedStyle(x.root()).visibility).not.toBe('hidden');
  });

  it('shows the saved report and the controls in the same update without an enrollment', async () => {
    const read = deferred<Response>();
    const x = workspace(() => read.promise);
    await waitFor(() => expect(x.reads()).toBe(1));
    expect(controls()).toBeNull();
    await act(async () => read.resolve(new Response(null, { status: 404 })));
    await waitFor(() => expect(controls()).toBeTruthy());
    expect(screen.getByRole('region', { name: 'Saved recurring mentions' })).toBeTruthy();
    expect(card()).toBeNull();
  });

  it('shows the controls after 4 seconds when the first read never returns', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    const x = workspace(() => new Promise<Response>(() => {}));
    await until(() => expect(x.reads()).toBe(1));
    await act(() => vi.advanceTimersByTimeAsync(3999));
    expect(controls()).toBeNull();
    await act(() => vi.advanceTimersByTimeAsync(1));
    expect(controls()).toBeTruthy();
    expect(card()).toBeNull();
  });

  it('shows the workspace from the first render for an account that can’t process', () => {
    const x = workspace(() => new Promise<Response>(() => {}), { canProcess: false });
    expect(controls()).toBeTruthy();
    const saved = screen.getByRole('region', { name: 'Saved recurring mentions' });
    expect(saved.compareDocumentPosition(controls()!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Check report access' })).toBeNull();
    expect(screen.getByRole('heading', { name: 'Recurring mentions' })).toBeTruthy();
    expect(getComputedStyle(x.root()).visibility).toBe('visible');
  });

  it('shows a missing sample and recovers on the next frame without polling', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    let missing = true;
    const x = workspace(() => missing ? new Response(null, { status: 503 }) : Response.json(progress));
    await until(() => expect(screen.getAllByText(/check progress. The app keeps trying/)).toHaveLength(1));
    expect(screen.queryByRole('button', { name: 'Check again' })).toBeNull();
    await act(() => vi.advanceTimersByTimeAsync(30000));
    expect(x.reads()).toBe(1);
    missing = false;
    act(() => websocketService.refreshReport());
    await until(() => expect(screen.getByRole('region', { name: 'Making your full report' })).toBeTruthy());
    expect(within(screen.getByRole('list', { name: 'Progress' })).getByText('Ready')).toBeTruthy();
    expect(screen.queryByText(/check progress. The app keeps trying/)).toBeNull();
  });

  it('reads progress at once after an enrollment command changes the enrollment', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    const x = await enrollable();
    await until(() => expect(screen.getByRole('region', { name: 'Saved recurring mentions' })).toBeTruthy());
    await until(() => expect(screen.getByRole('button', { name: 'Turn on analysis' }).hasAttribute('disabled')).toBe(false));
    fireEvent.click(screen.getByRole('button', { name: 'Turn on analysis' }));
    await until(() => screen.getByRole('dialog', { name: 'Review processing change' }));
    fireEvent.click(within(screen.getByRole('dialog', { name: 'Review processing change' }))
      .getByRole('button', { name: 'Confirm processing change' }));
    await until(() => screen.getByText('Enabled'));
    await settle();
    expect(x.reads()).toBe(2);
    await act(() => vi.advanceTimersByTimeAsync(1000));
    await until(() => expect(screen.getByRole('region', { name: 'Making your full report' })).toBeTruthy());
    expect(screen.queryByText('Saved report')).toBeNull();
    expect(x.reads()).toBe(2);
  });

  it('does not read progress again for the first enrollment view after mount', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    const x = await enrollable();
    await act(() => vi.advanceTimersByTimeAsync(1000));
    await settle();
    expect(x.reads()).toBe(1);
  });
});

it('explains early quote timeouts without reporting a changed quote', async () => {
  const { client } = open(progress);
  client.evidence.mockImplementation(limitedQuestions.evidence);
  fireEvent.click(await screen.findByRole('button', { name: /item.*2 fans/ }));
  expect(await screen.findByText('Opening this message took too long.')).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
  expect(await screen.findByText('This message can’t be opened right now.')).toBeTruthy();
  expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
  expect(client.evidence).toHaveBeenCalledTimes(2);
});

it('retries the first page on the next successful frame without duplicating successful reads', async () => {
  const hook = captureReport();
  const { client, fetcher } = open(progress);
  client.report.mockRejectedValueOnce(new Error('Unavailable'));
  await waitFor(() => expect(client.report).toHaveBeenCalledTimes(1));
  await readTwice(hook, fetcher);
  expect(await screen.findByRole('button', { name: /item.*2 fans/ })).toBeTruthy();
  await readTwice(hook, fetcher);
  expect(client.report).toHaveBeenCalledTimes(2);
});

it('recovers a stalled first page with a fresh deadline and cancels on teardown', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
  const { client } = open(progress);
  const signals: AbortSignal[] = [];
  const stalled: RecurringMentionsClient['report'] = (request, signal) => {
    signals.push(signal);
    if (signals.length === 1) return new Promise(() => {});
    return createRecurringMentionsClient(stalledBody(503)).report(request, signal);
  };
  client.report.mockImplementationOnce(stalled).mockImplementationOnce(stalled);
  await until(() => expect(signals).toHaveLength(1));
  await act(async () => vi.advanceTimersByTimeAsync(11_999));
  expect(signals[0].aborted).toBe(false);
  expect(client.report).toHaveBeenCalledTimes(1);
  await act(async () => vi.advanceTimersByTimeAsync(1));
  expect(signals[0].aborted).toBe(true);
  act(() => websocketService.refreshReport());
  await until(() => expect(signals).toHaveLength(2));
  expect(signals[1]).not.toBe(signals[0]);
  expect(signals[1].aborted).toBe(false);
  await act(async () => vi.advanceTimersByTimeAsync(15_000));
  act(() => websocketService.refreshReport());
  await until(() => expect(screen.getByRole('button', { name: /item.*2 fans/ })).toBeTruthy());
  expect(signals[1].aborted).toBe(true);
  expect(client.report).toHaveBeenCalledTimes(3);
  cleanup();
  const next = open(progress);
  next.client.report.mockImplementationOnce(stalled);
  await until(() => expect(signals).toHaveLength(3));
  cleanup();
  expect(signals[2].aborted).toBe(true);
  await act(async () => vi.advanceTimersByTimeAsync(30_000));
  expect(next.client.report).toHaveBeenCalledTimes(1);
});

it('reports denied progress without denying a successful saved read', async () => {
  const { client } = open(403);
  fireEvent.click(await screen.findByRole('button', { name: 'Open saved report' }));
  expect(await screen.findByRole('button', { name: 'Show quotes for item' })).toBeTruthy();
  expect(client.report).toHaveBeenCalledOnce();
  expect(within(screen.getByRole('region', { name: 'Saved recurring mentions' }))
    .getByText('We couldn’t check report progress.')).toBeTruthy();
  expect(screen.queryByText(/don’t have access/)).toBeNull();
});

it('retains the focused overview link when analytics starts again', async () => {
  const stop = startWith();
  try {
    await settle();
    open(progress, 'overview');
    const section = await screen.findByRole('region', { name: 'Report preparation' });
    const link = within(section).getByRole('link', { name: 'View progress' });
    link.focus();
    act(() => recheck('findings', 'starting'));
    expect(section.isConnected).toBe(true);
    expect(document.activeElement).toBe(link);
    expect(within(section).queryByText('Getting your report ready…')).toBeNull();
    expect(section.querySelector('[aria-valuenow]')).toBeNull();
    expect(websocketService['streams'].report.sample).toBeUndefined();
  } finally { cleanup(); stop(); }
});

it('holds the saved report until analytics opens', async () => {
  const stop = startWith({ findings: 'starting', analytics: 'starting' });
  try {
    await settle();
    workspace(() => new Response(null, { status: 404 }), { canProcess: false });
    await settle();
    expect(screen.queryByText('Saved report')).toBeNull();
    expect(screen.getByText('Getting your report ready…').closest('[aria-live="polite"]')).toBeTruthy();
    expect(controls()).toBeNull();
  } finally { cleanup(); stop(); }
});

it('retains the paid progress footprint while waiting again', async () => {
  const stop = startWith();
  try {
    await settle();
    workspace(() => Response.json(progress));
    const progressCard = await screen.findByRole('region', { name: 'Making your full report' });
    act(() => recheck('findings', 'starting'));
    expect(progressCard.isConnected).toBe(true);
    expect(within(progressCard).queryByRole('progressbar')).toBeNull();
    expect(screen.queryByText('Getting your report ready…')).toBeNull();
    expect(screen.queryByText('Getting your analytics ready…')).toBeNull();
  } finally { cleanup(); stop(); }
});

it.each(['unavailable', 'pending', 'refused'])('removes the old phrase and quote on a %s publication', async state => {
  const { client } = open(progress);
  fireEvent.click(await screen.findByRole('button', { name: /item.*2 fans/ }));
  await screen.findByRole('article', { name: 'Inbound message' });
  expect(document.body.textContent).toContain(findingsSourceText.replace('<img>', ''));
  if (state === 'refused') {
    client.report.mockRejectedValue(new Error('report_expired'));
    act(() => analyticsStore.setState({ publication: later }));
    await waitFor(() => expect(client.report.mock.calls.length).toBeGreaterThan(1));
  } else {
    act(() => analyticsStore.setState({ publication: null, publicationStatus: state }));
  }
  await waitFor(() => expect(screen.queryByRole('article', { name: 'Inbound message' })).toBeNull());
  expect(document.body.textContent).not.toContain(findingsSourceText.replace('<img>', ''));
  expect(screen.queryByText('“item”')).toBeNull();
});

it('replaces a report watch and stops delivery after close', async () => {
  const x = open(progress, 'overview');
  await screen.findByText('Making your full report');
  x.fetcher.mockImplementation(async () => Response.json({ ...progress, mode: 'paused' }));
  act(() => websocketService.refreshReport());
  await screen.findByText('Report paused');
  cleanup();
  act(() => websocketService.refreshReport());
  expect(x.fetcher).toHaveBeenCalledTimes(2);
});

it('retires completion and open evidence on a Bridge invalidation with maintenance held', async () => {
  const hook = captureReport();
  const x = open({ ...progress, running: 0, unreadable: 1, current_publication_id: identity.publication_id });
  await screen.findByText('Your full report is ready.');
  fireEvent.click(await screen.findByRole('button', { name: 'Show quotes for item' }));
  await screen.findByRole('region', { name: 'Quotes for item' });
  const reads = x.fetcher.mock.calls.length;
  expect(watches.has('report.watch')).toBe(true);
  act(() => watches.get('report.watch')!('invalidated', null));
  await settle();
  expect(x.fetcher).toHaveBeenCalledTimes(reads);
  expect(hook.value?.complete).toBe(false);
  expect(hook.value?.visibleKey).toBeNull();
  expect(hook.value?.page).toBeNull();
  expect(screen.queryByRole('region', { name: 'Quotes for item' })).toBeNull();
  expect(screen.queryByText('Your full report is ready.')).toBeNull();
});

it('delivers both subscriptions without a progress GET or a model status read', async () => {
  const finite = vi.spyOn(nlpDependenciesApi, 'get');
  workspace(() => Response.json(progress));
  await screen.findByRole('region', { name: 'Making your full report' });
  expect([...watches.keys()].sort()).toEqual(['model.watch', 'report.watch']);
  const files = filesReady(profile);
  files.acquisitions = [{ id: 'a'.repeat(32), kind: 'acquire', state: 'paused', verified_files: 1,
    saved_bytes: 250_000_000, total_bytes: 2_000_000_000, profile_id: 'sample', profile_sha256: profile,
    revision: '1', in_flight: false, resume_granularity: files.resume_granularity }];
  act(() => watches.get('model.watch')!('current', files));
  const card = await screen.findByRole('region', { name: 'Download paused' });
  expect(within(card).getByText('250 MB of 2 GB saved')).toBeTruthy();
  expect(finite).not.toHaveBeenCalled();
  expect(vi.mocked(fetch).mock.calls.some(([url]) => String(url).endsWith('/recurring-views/progress'))).toBe(false);
});

it('holds renewal until the report rows follow the new progress sample', async () => {
  vi.stubGlobal('fetch', vi.fn(() => new Promise(() => {})));
  const stop = startReadiness(vi.fn(), 'scope');
  const publish = (findings: 'ready' | 'starting') => acceptReadiness({ binding: 'scope', inbox: 'ready', findings, analytics: 'starting' });
  publish('ready');
  try {
    const { client } = open(progress);
    const button = await screen.findByRole('button', { name: /item.*2 fans/ });
    const body = button.closest('[data-result-slot]')!;
    const started = Promise.withResolvers<void>();
    const finish = Promise.withResolvers<void>();
    client.report.mockImplementationOnce(async request => {
      started.resolve();
      await finish.promise;
      return parseRecurringReport(reportFixture(request), request);
    });
    act(() => { publish('starting'); });
    expect(body.getAttribute('aria-busy')).toBe('true');
    act(() => { publish('ready'); });
    await started.promise;
    expect(body.getAttribute('aria-busy')).toBe('true');
    expect(screen.queryByText('Getting your report ready…')).toBeNull();
    finish.resolve();
    await screen.findByRole('button', { name: /item.*2 fans/ });
    expect(body.getAttribute('aria-busy')).toBeNull();
  } finally { cleanup(); stop(); }
});

it.each([
  ['card', 'ready', 'Your full report is ready.', 'Finding phrases…'],
  ['card', 'missing', 'Making your full report', 'Getting your report ready…'],
  ['overview', 'ready', 'Full report ready', 'Getting your report ready…'],
] as const)('says once in the %s with %s files that it is renewed, and doesn’t repeat “%s”', async (view, phase, text, words) => {
  vi.stubGlobal('fetch', vi.fn(() => new Promise(() => {})));
  const stop = startReadiness(vi.fn(), 'scope');
  const publish = (findings: 'ready' | 'starting') => acceptReadiness({ binding: 'scope', inbox: 'ready', findings, analytics: 'starting' });
  publish('ready');
  const heard = announcements();
  try {
    open(phase === 'ready' ? { ...progress, running: 0, unreadable: 1, current_publication_id: identity.publication_id } : progress, view, phase);
    await screen.findByText(text);
    await settle();
    heard.said.length = 0;
    vi.useFakeTimers();
    act(() => { publish('starting'); });
    await longGap(words, heard.said);
    act(() => { publish('ready'); });
    await pass(2000);
    vi.useRealTimers();
    expect(await screen.findByText(text)).toBeTruthy();
    expect(screen.queryByText(words)).toBeNull();
    expect(heard.said).toEqual([words]);
  } finally { vi.useRealTimers(); heard.stop(); cleanup(); stop(); }
});

it('keeps an early quote through a publication of the same message', async () => {
  const { client } = open(progress);
  fireEvent.click(await screen.findByRole('button', { name: /item.*2 fans/ }));
  const quote = await screen.findByRole('article', { name: 'Inbound message' });
  vi.useFakeTimers();
  act(() => analyticsStore.setState({ publication: later }));
  expect(screen.getByRole('article', { name: 'Inbound message' })).toBe(quote);
  await act(async () => vi.advanceTimersByTimeAsync(10));
  vi.useRealTimers();
  await waitFor(() => expect(client.evidence.mock.calls.at(-1)?.[0]).toMatchObject({ report_publication: later.publication_id }));
  expect(await screen.findByRole('article', { name: 'Inbound message' })).toBeTruthy();
});
