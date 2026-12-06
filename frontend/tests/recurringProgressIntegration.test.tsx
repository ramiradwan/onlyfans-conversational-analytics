import { webcrypto } from 'node:crypto';

import { ThemeProvider } from '@mui/material/styles';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { reportFixture } from './recurringMentionsFixture';
import { parseRecurringReport, type RecurringMentionsClient } from '../src/analytics/recurringMentions';
import { parseRecurringProgress, type RecurringProgress } from '../src/analytics/recurringProgress';
import { ReadingRate } from '../src/analytics/recurringReadingRate';
import { PaidRecurringReport } from '../src/components/analytics/PaidRecurringReport';
import { ReportOverviewRow } from '../src/components/dashboard/ReportOverviewRow';
import * as reportHooks from '../src/hooks/useRecurringReport';
import { nlpDependenciesApi, type ReportModelProgress } from '../src/services/nlpDependenciesApi';
import { setAnalyticsStoryState } from '../src/store/analyticsStore';
import { storyModelAnalyticsModel } from '../src/story-only/analyticsFixtures';
import { findingsAccount, findingsBaselineFixture as baseline, findingsSource } from '../src/story-only/findingsFixtures';
import { theme } from '../src/theme';

const profile = 'a'.repeat(64);
const progress: RecurringProgress = {
  schema_version: 'recurring-views-progress.v1', account_ref: baseline.account_ref, profile_sha256: profile,
  enrollment_id: 'invented-enrollment', source_revision: baseline.source_revision, mode: 'enabled', scan_complete: true,
  discovered: 3, pending: 0, running: 1, assessed: 2, partly_read: 0, unreadable: 0, notification_revision: 8, acknowledged_revision: 7,
};
let restore: () => void;
beforeEach(() => {
  vi.stubGlobal('crypto', webcrypto);
  restore = setAnalyticsStoryState({ status: 'model', isRefreshing: false, message: null,
    data: { ...storyModelAnalyticsModel, accountRef: baseline.account_ref, sourceRevision: baseline.source_revision,
      projectionGeneration: baseline.projection_generation, projectionDigest: baseline.projection_digest } });
});
afterEach(() => { cleanup(); restore(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

function open(status: RecurringProgress | number, view: 'card' | 'overview' = 'card', phase: ReportModelProgress['phase'] = 'ready') {
  const fetcher = vi.fn<typeof fetch>(async () => typeof status === 'number' ? new Response(null, { status }) : Response.json(status));
  vi.stubGlobal('fetch', fetcher);
  const client = {
    capability: vi.fn<RecurringMentionsClient['capability']>(),
    report: vi.fn<RecurringMentionsClient['report']>(async request => parseRecurringReport(reportFixture(request), request)),
    evidence: vi.fn<RecurringMentionsClient['evidence']>(async ref => findingsSource(ref)),
    context: vi.fn<RecurringMentionsClient['context']>(),
  } satisfies RecurringMentionsClient;
  const checkAccess = vi.fn();
  let rescope = (_scope: string) => {};
  if (view === 'overview') {
    vi.spyOn(reportHooks, 'useRecurringAccess').mockReturnValue({ account: findingsAccount, scope: 'fictional-session', client,
      access: { schema_version: 'paid-insights-pilot.v1', profile_sha256: profile, can_process: true, can_preview: false,
        can_acquire_preview: false, can_purchase: false }, checkAccess });
    vi.spyOn(nlpDependenciesApi, 'get').mockResolvedValue({ configured: true, selected: null, failure: null,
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

// Lets a test request reads without waiting for the poll interval.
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

describe('saved report progress', () => {
  it('opens a verified early quote and returns from the partial report', async () => {
    const { client, fetcher } = open(progress);
    fireEvent.click(await screen.findByRole('button', { name: /item.*2 fans/ }));
    expect(fetcher).toHaveBeenCalledWith('/api/v1/nlp/recurring-views/progress',
      expect.objectContaining({ credentials: 'same-origin', cache: 'no-store', redirect: 'error' }));
    expect((await screen.findByRole('blockquote')).querySelector('mark')?.textContent).toBe('item');
    expect(client.evidence).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    fireEvent.click(await screen.findByRole('button', { name: /Show all/ }));
    expect(screen.getByText('2 of 3 messages. Counts can still change.').getAttribute('role')).toBe('status');
    await screen.findByRole('button', { name: 'Show quotes for item' });
    fireEvent.click(screen.getByRole('button', { name: 'Back to progress' }));
    expect(await screen.findByRole('button', { name: /item.*2 fans/ })).toBeTruthy();
  });

  it('opens the saved report automatically after publication acknowledges matching coverage', async () => {
    const { client } = open({ ...progress, running: 0, unreadable: 1, acknowledged_revision: 8 });
    await screen.findByText('Your full report is ready.');
    expect(await screen.findByRole('button', { name: 'Show quotes for item' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Back to progress' })).toBeNull();
    expect(client.report).toHaveBeenCalledTimes(1);
  });

  it('holds a terminal read until its notification is acknowledged', async () => {
    open({ ...progress, running: 0, unreadable: 1 });
    await screen.findByText('Your report opens here by itself');
    expect(screen.queryByText('Your full report is ready.')).toBeNull();
    expect(await screen.findByText("1 couldn't be read and don't count")).toBeTruthy();
  });

  it('keeps partially read messages in report coverage and their verified phrases available', async () => {
    const { client } = open({ ...progress, running: 0, partly_read: 1, acknowledged_revision: 8 });
    client.report.mockImplementation(async request => {
      const result = reportFixture(request);
      result.coverage = { ...result.coverage!, partial_messages: 1, uncertain_messages: 0 };
      return parseRecurringReport(result, request);
    });
    await screen.findByText('Your full report is ready.');
    expect(await screen.findByRole('button', { name: 'Show quotes for item' })).toBeTruthy();
  });

  it('withholds old phrases when the scan has a newer source revision', async () => {
    const { client } = open({ ...progress, source_revision: baseline.source_revision + 1 });
    await screen.findByText('2 of 3 messages');
    expect(screen.queryByRole('button', { name: /item.*2 fans/ })).toBeNull();
    expect(client.report).not.toHaveBeenCalled();
  });

  it('links Overview to live progress without reading a report page during processing', async () => {
    const { client } = open(progress, 'overview');
    await screen.findByText('Reading each message · 2 of 3');
    expect(screen.getByRole('link', { name: 'View progress' }).getAttribute('href')).toBe('/analytics#recurring-report');
    expect(client.report).not.toHaveBeenCalled();
  });

  it('offers Open report in Overview once the matching publication is available', async () => {
    const { client } = open({ ...progress, running: 0, unreadable: 1, acknowledged_revision: 8 }, 'overview');
    expect((await screen.findByRole('link', { name: 'Open report' })).getAttribute('href')).toBe('/analytics#recurring-report');
    expect(client.report).toHaveBeenCalledTimes(1);
  });

  it('reports reading during discovery without claiming a final total', async () => {
    open({ ...progress, scan_complete: false });
    await screen.findByText('2 read so far');
    expect(screen.getByText('3 found so far')).toBeTruthy();
    expect(screen.queryByRole('progressbar')).toBeNull();
  });

  it('rejects counters from the wrong account, profile, or revision order', () => {
    expect(() => parseRecurringProgress(progress, 'unrelated', profile)).toThrow();
    expect(() => parseRecurringProgress(progress, progress.account_ref, 'unrelated')).toThrow();
    expect(() => parseRecurringProgress({ ...progress, acknowledged_revision: 9 }, progress.account_ref, profile)).toThrow();
    expect(() => parseRecurringProgress({ ...progress, discovered: 1 }, progress.account_ref, profile)).toThrow();
  });

  it('does not open a quote when a saved source changes', async () => {
    const { client } = open(progress);
    client.evidence.mockImplementation(async ref => ({ ...findingsSource(ref), direction: 'outbound' }));
    fireEvent.click(await screen.findByRole('button', { name: /item.*2 fans/ }));
    await waitFor(() => expect(screen.getByRole('alert').textContent).toMatch(/quote could not be verified/));
    expect(screen.queryByRole('blockquote')).toBeNull();
  });

  it.each(filePhases.flatMap(phase => [[phase, 404], [phase, 503]] as const))(
    'shows the saved report while the analysis files are %s and progress reads %i', async (phase, status) => {
      open(status, 'card', phase);
      expect(await screen.findByRole('region', { name: 'Saved recurring mentions' })).toBeTruthy();
    });

  it('shows current progress instead of the saved report before the analysis files are ready', async () => {
    open(progress, 'card', 'installed');
    expect(await screen.findByRole('button', { name: /item.*2 fans/ })).toBeTruthy();
    expect(within(screen.getByRole('list', { name: 'Progress' })).getByText('Prepare the analysis files')).toBeTruthy();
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
    const { fetcher } = open({ ...progress, running: 0, unreadable: 1, acknowledged_revision: 8 }, view);
    const ready = view === 'card' ? 'Your full report is ready.' : 'Full report ready';
    await screen.findByText(ready);
    if (view === 'card') {
      fireEvent.click(await screen.findByRole('button', { name: 'Show quotes for item' }));
      await screen.findByRole('region', { name: 'Quotes for item' });
    }
    fetcher.mockImplementation(async () => new Response(null, { status: 503 }));
    await readTwice(hook, fetcher);
    expect(screen.getByText(ready)).toBeTruthy();
    expect(screen.queryAllByText('Couldn’t check progress')).toHaveLength(0);
    expect(screen.queryAllByText('Making your full report')).toHaveLength(0);
    if (view === 'card') expect(screen.getByRole('region', { name: 'Quotes for item' })).toBeTruthy();
  });

  it('shows the error state when no progress was verified for the current scope', async () => {
    const hook = captureReport();
    const { fetcher, rescope } = open(progress);
    await screen.findByText('2 of 3 messages');
    fetcher.mockImplementation(async () => new Response(null, { status: 503 }));
    rescope('another-session');
    expect(await screen.findAllByText('Couldn’t check progress')).not.toHaveLength(0);
    expect(hook.value?.current).toBeNull();
    expect(screen.getByRole('button', { name: 'Check again' })).toBeTruthy();
  });

  it('counts the messages read so far in the partial report during discovery', async () => {
    open({ ...progress, scan_complete: false });
    fireEvent.click(await screen.findByRole('button', { name: /Show all/ }));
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
