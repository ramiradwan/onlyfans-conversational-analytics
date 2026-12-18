import { webcrypto } from 'node:crypto';

import { ThemeProvider } from '@mui/material/styles';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { useCallback, useState } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useStore } from 'zustand';

import { AnalyticsClientError } from '../src/analytics';
import { findingsScope, type FindingsScope } from '../src/analytics/findingsPublication';
import { FindingsClientError, type FindingsClient } from '../src/analytics/findingsClient';
import { FindingsContractError, parseFindings, parseGroupedFindings, type FindingsRequest } from '../src/analytics/findingsContract';
import type { LiteralsClient } from '../src/analytics/literalsClient';
import { parseLiterals } from '../src/analytics/literalsContract';
import { AnalyticsPresentation } from '../src/components/analytics/AnalyticsPresentation';
import { TaskFindings } from '../src/components/analytics/TaskFindings';
import { FINDINGS } from '../src/config/endpoints';
import { recheck, startReadiness } from '../src/services/startupReadiness';
import { analyticsStore, createAnalyticsStore } from '../src/store/analyticsStore';
import { createFindingsStore, type FindingsStore } from '../src/store/findingsStore';
import { createLiteralsStore, type LiteralsStore } from '../src/store/literalsStore';
import { bridgeTransportStore, createBridgeTransportStore } from '../src/store/transportStore';
import { identity, findingsBaselineFixture as baseline, findingsResponse, findingsFilteredResponse, findingsSource, findingsSourceText, findingsSubsetResponse, groupedFindingsResponse } from '../src/story-only/findingsFixtures';
import { storyBaselineState, storyDateRange } from '../src/story-only/analyticsFixtures';
import { literalsResponse } from '../src/story-only/literalsFixtures';
import { theme } from '../src/theme';
import AnalyticsView from '../src/views/AnalyticsView';
import { analyticsUpdateFixture } from './analyticsFixture';
import { context } from './questionFixture';

let store: FindingsStore;
let literalStore: LiteralsStore;
beforeEach(() => vi.stubGlobal('crypto', webcrypto));
afterEach(() => { cleanup(); store?.actions.dispose(); literalStore?.actions.dispose(); vi.unstubAllGlobals(); });
function setup(overrides: Partial<FindingsClient> = {}, view: 'grouped' | null = null, onRefreshBaseline?: () => Promise<void>,
  parentRefresh?: (setBaseline: (value: FindingsScope | null) => void) => Promise<void>) {
  const api: FindingsClient = { read: vi.fn(async (request) => parseFindings(request.category_filter ? findingsFilteredResponse(request) : findingsResponse(request), request)),
    evidence: vi.fn(async (reference) => findingsSource(reference)), ...overrides };
  store = createFindingsStore(api, { view }); let state = context(); const listeners = new Set<() => void>();
  const literalApi: LiteralsClient = { read: vi.fn(async (request) => parseLiterals(literalsResponse(request), request)),
    evidence: vi.fn(async (reference) => findingsSource(reference)) };
  literalStore = createLiteralsStore(literalApi);
  const transport = { getState: () => state, subscribe: (listener: () => void) => { listeners.add(listener); return () => { listeners.delete(listener); }; } };
  const ownedStore = store;
  const panel = (nextBaseline: FindingsScope | null, nextStore = ownedStore, nextTransport = transport, refresh = onRefreshBaseline) =>
    <ThemeProvider theme={theme}><TaskFindings baseline={nextBaseline} controller={nextStore} literalsController={literalStore}
      transport={nextTransport} onRefreshBaseline={refresh} /></ThemeProvider>;
  function Parent() {
    const [accepted, setAccepted] = useState<FindingsScope | null>(baseline);
    const refresh = useCallback(async () => { await parentRefresh?.(setAccepted); }, [parentRefresh]);
    return panel(accepted, ownedStore, transport, refresh);
  }
  const rendered = render(parentRefresh ? <Parent /> : panel(baseline));
  return { api, literalApi, rendered, transport,
    rerender: (nextBaseline: FindingsScope | null, nextStore = ownedStore, nextTransport = transport) => rendered.rerender(panel(nextBaseline, nextStore, nextTransport)),
    revisit: () => render(panel(baseline)),
    update: (next: typeof state) => { state = next; listeners.forEach((listener) => listener()); } };
}

function pricingFinding(request: FindingsRequest) {
  const result = findingsResponse(request);
  result.tasks[0].rows[0].display_label = 'Pricing questions';
  result.comparison.tasks[0].rows[0].display_label = 'Pricing questions';
  return result;
}

describe('TaskFindings', () => {
  it('shows no first value before admitted saved evidence', async () => {
    let release!: () => void;
    const pending = new Promise<void>((resolve) => { release = resolve; });
    setup({ read: async request => {
      await pending;
      return parseFindings(pricingFinding(request), request);
    } });
    await waitFor(() => expect(store.getState().status).toBe('loading'));
    const loading = screen.getByRole('region', { name: 'Insights', busy: true });
    expect(loading.querySelectorAll('.MuiSkeleton-root')).toHaveLength(4);
    expect(within(loading).queryByText('Loading saved text analysis…')).toBeNull();
    expect(within(loading).queryByRole('progressbar')).toBeNull();
    expect(within(loading).queryByText(/fully read|\d\s*%|updates by itself/)).toBeNull();
    expect(screen.queryByText('Your first insights are ready')).toBeNull();
    expect(screen.queryByRole('button', { name: 'See all topics' })).toBeNull();
    await act(async () => { release(); await pending; });
    expect(await screen.findByText('Your first insights are ready')).toBeTruthy();
  });

  it('uses complete topic support and keeps saved-window evidence and uncertainty', async () => {
    setup({ read: async request => parseFindings(pricingFinding(request), request) });
    const headline = await screen.findByRole('heading', { name: /^One topic appears in 50\s*% of fully read messages$/ });
    expect(headline).toBeTruthy();
    expect(screen.getByText(/Available message dates:.*All directions/)).toBeTruthy();
    expect(screen.getAllByText(/A missing result doesn’t mean the topic or phrase was absent/)).toHaveLength(4);
    expect(screen.getByRole('button', { name: /Topics source .*Pricing questions/ })).toBeTruthy();
    const summary = screen.getByRole('region', { name: 'Your first insights are ready' });
    const head = within(summary).getByRole('heading', { name: 'Your first insights are ready' }).closest('.onboarding-surface-head');
    expect(head?.querySelector('.onboarding-spot svg')).toBeTruthy();
    expect(summary.getAttribute('data-composition')).toBe('first-value');
    expect(within(summary).getByText(/^50\s*%$/)).toBeTruthy();
    expect(within(summary).getByText(/Available message dates:.*All directions.*All conversations/)).toBeTruthy();
    expect(within(summary).getByText('Topics are based on 2 fully read messages.')).toBeTruthy();
    expect(within(summary).getByText(/Processing was paused when these findings were saved/)).toBeTruthy();
    expect(within(summary).getByText(/original analysis files to resume processing/)).toBeTruthy();
  });

  it('keeps previous-only findings and unknown coverage without showing first value', async () => {
    setup({ read: async request => {
      const result = pricingFinding(request);
      const topics = result.tasks[0];
      const previous = result.comparison.tasks[0];
      result.comparison.tasks[0] = { ...topics };
      result.comparison.effective_window = { scope: 'effective', start: result.comparison.requested_window!.start,
        end: result.comparison.requested_window!.start };
      result.tasks[0] = { ...previous, availability: 'pending', scan_complete: false };
      result.tasks[1] = result.comparison.tasks[1];
      result.evidence_page = { ...result.evidence_page, total: 0, items: [] };
      return parseFindings(result, request);
    } });
    expect(await screen.findByRole('heading', { name: 'Insights' })).toBeTruthy();
    expect(screen.queryByText('Your first insights are ready')).toBeNull();
    expect(screen.queryByRole('button', { name: 'See all topics' })).toBeNull();
    expect(within(screen.getByRole('table', { name: 'Previous Topics findings' })).getByText(/^50\s*%$/)).toBeTruthy();
    expect(within(screen.getByRole('table', { name: 'Topics findings' })).getByText('Unavailable')).toBeTruthy();
    expect(screen.queryByText('Not enough messages yet')).toBeNull();
    const summary = screen.getByRole('region', { name: 'Insights' });
    expect(within(summary).queryByText(/fully read|\d\s*%/)).toBeNull();
    expect(within(summary).queryByRole('progressbar')).toBeNull();
    expect(summary.querySelector('[data-visual="finding-bar"]')).toBeNull();
  });

  it('plays the glow and bar arrival once across visits and windows within the same owner', async () => {
    const h = setup();
    const first = await screen.findByRole('region', { name: 'Your first insights are ready' });
    expect(first.style.backgroundImage || getComputedStyle(first).backgroundImage).toContain('surface-glow');
    expect(getComputedStyle(first.querySelector<HTMLElement>('[data-visual="finding-bar"]')!).animation).toContain('240ms');
    h.rendered.unmount();
    const revisit = h.revisit();
    await screen.findByRole('table', { name: 'Topics findings' });
    const later = screen.getByRole('region', { name: 'Insights' });
    expect(getComputedStyle(later).backgroundImage).not.toContain('surface-glow');
    expect(getComputedStyle(later.querySelector<HTMLElement>('[data-visual="finding-bar"]')!).animation).not.toContain('240ms');
    revisit.rerender(<ThemeProvider theme={theme}><TaskFindings baseline={{ ...baseline, requested_window: {
      ...baseline.requested_window, end: '2026-09-20T23:59:59.999Z' } }} controller={store}
      literalsController={literalStore} transport={h.transport} /></ThemeProvider>);
    await screen.findByRole('table', { name: 'Topics findings' });
    const endDate = new Intl.DateTimeFormat(undefined, { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' }).format(new Date('2026-09-20'));
    expect(screen.getByText(/^Requested dates:/).textContent).toContain(endDate);
    const sameOwner = screen.getByRole('region', { name: 'Insights', exact: true });
    expect(getComputedStyle(sameOwner).backgroundImage).not.toContain('surface-glow');
    expect(getComputedStyle(sameOwner.querySelector<HTMLElement>('[data-visual="finding-bar"]')!).animation).not.toContain('240ms');
    const owner = context();
    act(() => h.update({ ...owner, session: { connection_id: 'synthetic-connection', bridge_session_id: 'synthetic-session',
      creator_account_id: owner.creatorAccountId!, negotiated_protocol_version: '2', server_version: 'synthetic' } }));
    const newSession = await screen.findByRole('region', { name: 'Your first insights are ready' });
    expect(getComputedStyle(newSession).backgroundImage).toContain('surface-glow');
    expect(getComputedStyle(newSession.querySelector<HTMLElement>('[data-visual="finding-bar"]')!).animation).toContain('240ms');
  });

  it('provides a 240 ms transform-only entrance and a reduced-motion end state', async () => {
    setup({ read: async request => parseGroupedFindings(await groupedFindingsResponse(request), request) }, 'grouped');
    const summary = await screen.findByRole('region', { name: 'Your first insights are ready' });
    const [bar, second] = summary.querySelectorAll<HTMLElement>('[data-visual="finding-bar"]');
    expect(getComputedStyle(bar).animation).toContain('240ms');
    expect(getComputedStyle(bar).animationDelay).toBe('0ms');
    expect(getComputedStyle(second).animationDelay).toBe('40ms');
    const rules = Array.from(document.styleSheets).flatMap(sheet => Array.from(sheet.cssRules));
    expect(rules.some(rule => rule.cssText.includes('prefers-reduced-motion: reduce')
      && rule.cssText.includes(bar.classList[bar.classList.length - 1])
      && /animation:\s*none/.test(rule.cssText))).toBe(true);
    expect(getComputedStyle(bar).width).toBe('50%');
    expect(rules.some(rule => rule.cssText.includes('@keyframes') && rule.cssText.includes('scaleX(0)')
      && rule.cssText.includes('scaleX(1)'))).toBe(true);
  });

  it('opens All topics with keyboard focus, includes grouped and ungrouped rows, and restores focus', async () => {
    setup({ read: async request => parseGroupedFindings(await groupedFindingsResponse(request), request) }, 'grouped');
    const trigger = await screen.findByRole('button', { name: 'See all topics' });
    expect(trigger.matches('.MuiButton-contained.MuiButton-colorPrimary')).toBe(true);
    trigger.focus();
    fireEvent.click(trigger, { detail: 0 });
    const dialog = await screen.findByRole('dialog', { name: 'All topics' });
    expect(within(dialog).getByText('Based on 2 fully read messages.')).toBeTruthy();
    expect(within(dialog).getByRole('heading', { name: 'Mentions', exact: true })).toBeTruthy();
    expect(within(dialog).getByRole('table', { name: 'Topics findings · Subjects' })).toBeTruthy();
    expect(within(dialog).getByRole('table', { name: 'Topics findings · Formats café 😀' })).toBeTruthy();
    expect(within(dialog).getByRole('table', { name: 'Mentions findings · Ungrouped categories' })).toBeTruthy();
    const close = within(dialog).getByRole('button', { name: 'Close' });
    expect(close.matches('.MuiButton-contained.MuiButton-colorPrimary')).toBe(true);
    expect(document.activeElement).toBe(dialog);
    fireEvent.keyDown(dialog, { key: 'Tab', shiftKey: true });
    expect(document.activeElement).toBe(close);
    fireEvent.keyDown(close, { key: 'Tab' });
    screen.getByTestId('sentinelEnd').focus();
    expect(dialog.contains(document.activeElement)).toBe(true);
    fireEvent.keyDown(close, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'All topics' })).toBeNull());
    expect(document.activeElement).toBe(trigger);
    fireEvent.click(trigger, { detail: 0 });
    fireEvent.click(await screen.findByRole('button', { name: 'Close' }));
    await waitFor(() => expect(document.activeElement).toBe(trigger));
    fireEvent.click(trigger, { detail: 0 });
    const reopened = await screen.findByRole('dialog', { name: 'All topics' });
    const group = within(reopened).getByRole('table', { name: 'Topics findings · Subjects' });
    fireEvent.click(within(group).getByRole('button', { name: 'View sources for Topics: Second category' }));
    expect(await screen.findByRole('heading', { name: 'Selected category: Topics · Second category' })).toBe(document.activeElement);
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('shows unavailable copy without implying active work or a retry for a failed first read', async () => {
    setup({ read: async () => { throw new FindingsClientError('error', 'Text analysis results could not be loaded.'); } });
    expect(await screen.findByText('Insights aren’t available right now.')).toBeTruthy();
    const card = screen.getByRole('region', { name: 'Insights' });
    expect(card.getAttribute('data-composition')).toBe('first-value');
    const status = within(card).getByRole('status');
    expect(status.getAttribute('data-tone')).toBe('attention');
    expect(status.querySelector('svg')).toBeTruthy();
    expect(screen.queryByText('Insights couldn’t load. This page tries again by itself.')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Refresh saved findings' })).toBeNull();
  });

  it.each(['building', 'failed', 'pending', 'failed twice'] as const)('retries a rejected publication lookup once when the initial outcome is %s', async (initial) => {
    const transport = { getState: context, subscribe: () => () => undefined };
    let rejectInitial!: (error: Error) => void;
    const pending = new Promise<never>((_, reject) => { rejectInitial = reject; });
    const building = new FindingsContractError();
    const readPublication = vi.fn().mockResolvedValue(identity);
    if (initial === 'pending') readPublication.mockReturnValueOnce(pending);
    else readPublication.mockRejectedValueOnce(initial === 'building' ? building : new Error('not ready'));
    if (initial === 'failed twice') readPublication.mockRejectedValueOnce(building);
    const fetchUpdate = vi.fn().mockRejectedValueOnce(new AnalyticsClientError({
      status: 503, code: 'analytics_projection_building', message: 'Building', availability: 'building', retryable: true,
    })).mockResolvedValue(analyticsUpdateFixture());
    const analytics = createAnalyticsStore({ source: transport, fetchUpdate, readPublication, subscribePublications: () => () => undefined });
    const read = vi.fn(async (request: FindingsRequest) => parseFindings(findingsResponse(request), request));
    store = createFindingsStore({ read, evidence: vi.fn(async (reference) => findingsSource(reference)) });
    const dateRange = { startDate: '2026-09-18', endDate: '2026-09-19' };
    function FindingsFromStore() {
      const current = useStore(analytics, ({ publication }) => publication);
      return <ThemeProvider theme={theme}><TaskFindings baseline={current && findingsScope(current, dateRange)}
        controller={store} transport={transport} /></ThemeProvider>;
    }
    vi.useFakeTimers();
    try {
      render(<FindingsFromStore />);
      await act(async () => { await analytics.getState().actions.activate(); });
      expect(analytics.getState().state.status).toBe('building');
      expect(screen.getByText('Insights aren’t available right now.')).toBeTruthy();
      expect(read).not.toHaveBeenCalled();
      await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
      if (initial === 'pending') {
        expect(readPublication).toHaveBeenCalledOnce();
        await act(async () => { rejectInitial(building); });
      }
      expect(fetchUpdate).toHaveBeenCalledTimes(2);
      expect(readPublication).toHaveBeenCalledTimes(2);
      if (initial === 'failed twice') {
        expect(analytics.getState().publication).toBeNull();
        expect(screen.getByText('Insights aren’t available right now.')).toBeTruthy();
      } else {
        expect(analytics.getState().publication).toEqual(identity);
        expect(screen.getByRole('region', { name: 'Your first insights are ready' })).toBeTruthy();
      }
      await act(async () => { await analytics.getState().actions.refresh(); });
      expect(readPublication).toHaveBeenCalledTimes(2);
    } finally {
      analytics.getState().actions.deactivate();
      vi.useRealTimers();
    }
  });

  it('shows first saved insights through the analytics entry and keeps them seen when revisiting', async () => {
    const previous = analyticsStore.getState();
    const transport = vi.spyOn(bridgeTransportStore, 'getState').mockReturnValue(context());
    const dateRange = { startDate: '2026-09-18', endDate: '2026-09-19' };
    const accepted = { ...storyBaselineState, data: { ...storyBaselineState.data!,
      accountRef: baseline.account_ref, sourceRevision: baseline.source_revision } };
    const request: FindingsRequest = {
      baseline: findingsScope(identity, dateRange), direction: 'all', conversation_ref: null,
      conversation_offset: 0, conversation_limit: 50, evidence_offset: 0, evidence_limit: 50, view: 'grouped',
    };
    const response = await groupedFindingsResponse(request);
    const fetcher = vi.fn(async (url: string) => url.startsWith(FINDINGS)
      ? Response.json(response) : Response.json({}, { status: 503 }));
    vi.stubGlobal('fetch', fetcher);
    analyticsStore.setState({ state: accepted, dateRange, publication: identity });
    try {
      const firstVisit = render(<ThemeProvider theme={theme}><AnalyticsView /></ThemeProvider>);
      fireEvent.click(screen.getByRole('tab', { name: 'Text analysis' }));
      expect(await screen.findByRole('region', { name: 'Your first insights are ready' })).toBeTruthy();
      firstVisit.unmount();
      render(<ThemeProvider theme={theme}><AnalyticsView /></ThemeProvider>);
      fireEvent.click(screen.getByRole('tab', { name: 'Text analysis' }));
      expect(await screen.findByRole('region', { name: 'Insights', exact: true })).toBeTruthy();
      expect(fetcher.mock.calls.filter(([url]) => url.startsWith(FINDINGS))).toHaveLength(2);
    } finally {
      cleanup();
      analyticsStore.setState(previous);
      transport.mockRestore();
    }
  });

  it('displays a newly published saved finding without another message or refresh click', async () => {
    const nextBaseline = { ...baseline, publication_revision: 3, publication_id: '1123456789ab4def8123456789abcdef' };
    const refresh = vi.fn(async () => {});
    const read = vi.fn<FindingsClient['read']>(async request => {
      if (request.baseline.publication_revision === baseline.publication_revision) {
        throw new FindingsClientError('building', 'Saved findings aren’t ready yet.');
      }
      return parseFindings(findingsResponse(request), request);
    });
    const h = setup({ read }, null, refresh);
    const status = await screen.findByText('Saved findings aren’t ready yet.');
    const card = within(screen.getByRole('region', { name: 'Insights', exact: true }));
    expect(card.getByRole('status').contains(status)).toBe(true);
    expect(card.queryByRole('progressbar')).toBeNull();
    expect(card.queryByText(/\d\s*%|fully read|updates by itself|being updated|tries again/i)).toBeNull();
    expect(status.closest('[data-visual="findings-summary"]')?.querySelector('[data-visual="finding-bar"]')).toBeNull();
    expect(screen.queryByRole('table', { name: 'Topics findings' })).toBeNull();
    expect(screen.queryByText('Your first insights are on the way')).toBeNull();
    h.rerender(nextBaseline);
    const table = await screen.findByRole('table', { name: 'Topics findings' });
    expect(within(table).getByText('Example topic')).toBeTruthy();
    expect(screen.getByRole('region', { name: 'Your first insights are ready' })).toBeTruthy();
    expect(store.getState().result?.publication.publication_revision).toBe(nextBaseline.publication_revision);
    expect(read).toHaveBeenLastCalledWith(expect.objectContaining({ baseline: nextBaseline }), expect.any(AbortSignal));
    expect(refresh).not.toHaveBeenCalled();
  });
  it('refreshes the accepted baseline before reading a newly published paused generation', async () => {
    const nextBaseline = { ...baseline, publication_revision: 3, publication_id: '1123456789ab4def8123456789abcdef' };
    let release!: () => void;
    const pending = new Promise<void>((resolve) => { release = resolve; });
    const refreshBaseline = vi.fn(async (setBaseline: (value: FindingsScope | null) => void) => {
      setBaseline(null);
      await pending;
      setBaseline(nextBaseline);
    });
    const read = vi.fn<FindingsClient['read']>(async (request) => {
      return parseFindings(findingsResponse(request), request);
    });
    setup({ read }, null, undefined, refreshBaseline);
    await screen.findByRole('table', { name: 'Topics findings' });
    fireEvent.click(screen.getByRole('button', { name: 'Refresh saved findings' }));
    expect(refreshBaseline).toHaveBeenCalledTimes(1);
    expect(read).toHaveBeenCalledTimes(1);
    await act(async () => { release(); await pending; });
    await screen.findByRole('table', { name: 'Topics findings' });
    expect(store.getState().result?.publication.publication_revision).toBe(nextBaseline.publication_revision);
    expect(read.mock.calls.slice(1).every(([request]) => request.baseline.publication_revision === nextBaseline.publication_revision)).toBe(true);
  });
  it('reloads an unchanged baseline after one explicit refresh and blocks repeated clicks', async () => {
    let release!: () => void;
    const pending = new Promise<void>((resolve) => { release = resolve; });
    const refreshBaseline = vi.fn(() => pending);
    const { api } = setup({}, null, refreshBaseline);
    await screen.findByRole('table', { name: 'Topics findings' });
    const button = screen.getByRole('button', { name: 'Refresh saved findings' });
    fireEvent.click(button);
    expect((button as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(button);
    expect(refreshBaseline).toHaveBeenCalledTimes(1);
    expect(api.read).toHaveBeenCalledTimes(1);
    await act(async () => { release(); await pending; });
    await waitFor(() => expect(api.read).toHaveBeenCalledTimes(2));
    await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(false));
    expect(api.read).toHaveBeenLastCalledWith(expect.objectContaining({ baseline }), expect.any(AbortSignal));
  });
  it('does not reload the previous baseline when its refresh rejects', async () => {
    const refreshBaseline = vi.fn(async () => { throw new Error('Unavailable'); });
    const { api } = setup({}, null, refreshBaseline);
    await screen.findByRole('table', { name: 'Topics findings' });
    const button = screen.getByRole('button', { name: 'Refresh saved findings' });
    fireEvent.click(button);
    await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(false));
    expect(refreshBaseline).toHaveBeenCalledTimes(1);
    expect(api.read).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('table', { name: 'Topics findings' })).toBeTruthy();
  });
  it('releases a failed refresh subscription before accepting another explicit refresh', async () => {
    const refreshBaseline = vi.fn(async () => {});
    const x = setup({}, null, refreshBaseline);
    await screen.findByRole('table', { name: 'Topics findings' });
    const subscribe = vi.spyOn(x.transport, 'subscribe').mockImplementationOnce(() => {
      throw new Error('Unavailable');
    });
    const button = screen.getByRole('button', { name: 'Refresh saved findings' });
    fireEvent.click(button);
    await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(false));
    expect(refreshBaseline).not.toHaveBeenCalled();
    expect(x.api.read).toHaveBeenCalledTimes(1);
    subscribe.mockRestore();
    fireEvent.click(button);
    await waitFor(() => expect(x.api.read).toHaveBeenCalledTimes(2));
    expect(refreshBaseline).toHaveBeenCalledTimes(1);
  });
  it('releases a refresh even when its subscription cleanup throws', async () => {
    const refreshBaseline = vi.fn(async () => {});
    const x = setup({}, null, refreshBaseline);
    await screen.findByRole('table', { name: 'Topics findings' });
    const original = x.transport.subscribe;
    vi.spyOn(x.transport, 'subscribe').mockImplementationOnce(listener => {
      const unsubscribe = original(listener);
      return () => { unsubscribe(); throw new Error('Unavailable'); };
    });
    const button = screen.getByRole('button', { name: 'Refresh saved findings' });
    fireEvent.click(button);
    await waitFor(() => expect(x.api.read).toHaveBeenCalledTimes(2));
    await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(button);
    await waitFor(() => expect(x.api.read).toHaveBeenCalledTimes(3));
    expect(refreshBaseline).toHaveBeenCalledTimes(2);
  });
  it('discards a pending baseline-refresh continuation after unmount', async () => {
    let release!: () => void;
    const pending = new Promise<void>((resolve) => { release = resolve; });
    const x = setup({}, null, () => pending);
    await screen.findByRole('table', { name: 'Topics findings' });
    const reload = vi.spyOn(store.actions, 'reload');
    fireEvent.click(screen.getByRole('button', { name: 'Refresh saved findings' }));
    x.rendered.unmount();
    await act(async () => { release(); await pending; });
    expect(reload).not.toHaveBeenCalled();
    expect(x.api.read).toHaveBeenCalledTimes(1);
  });
  it.each(['account', 'session', 'disconnect', 'direction', 'dates', 'controller', 'transport'] as const)(
    'discards a pending baseline-refresh continuation after the %s scope changes', async (change) => {
      let release!: () => void;
      const pending = new Promise<void>((resolve) => { release = resolve; });
      const x = setup({}, null, () => pending);
      await screen.findByRole('table', { name: 'Topics findings' });
      const reload = vi.spyOn(store.actions, 'reload');
      fireEvent.click(screen.getByRole('button', { name: 'Refresh saved findings' }));
      if (change === 'account') act(() => x.update({ ...context(), creatorAccountId: 'other-synthetic-account' }));
      if (change === 'session') act(() => x.update({ ...context(), session: {
        connection_id: '10000000-0000-4000-8000-000000000001',
        bridge_session_id: '20000000-0000-4000-8000-000000000001', creator_account_id: context().creatorAccountId,
        negotiated_protocol_version: '2', server_version: 'example' } }));
      if (change === 'disconnect') act(() => {
        x.update({ ...context(), connection: 'disconnected' });
        x.update(context());
      });
      if (change === 'direction') {
        fireEvent.mouseDown(screen.getByRole('combobox', { name: 'Message direction' }));
        fireEvent.click(screen.getByRole('option', { name: 'Received messages' }));
      }
      if (change === 'dates') x.rerender({ ...baseline, requested_window: {
        ...baseline.requested_window, start: '2026-09-19T00:00:00.000Z' } });
      if (change === 'controller') {
        const next = createFindingsStore({ read: async request => parseFindings(findingsResponse(request), request),
          evidence: async reference => findingsSource(reference) });
        x.rerender(baseline, next);
      }
      if (change === 'transport') x.rerender(baseline, store, {
        getState: () => context(), subscribe: () => () => {} });
      await waitFor(() => expect(store.getState().status).not.toBe('loading'));
      const reads = vi.mocked(x.api.read).mock.calls.length;
      await act(async () => { release(); await pending; });
      expect(reload).not.toHaveBeenCalled();
      expect(x.api.read).toHaveBeenCalledTimes(reads);
    });
  it('shows declared unions, overlapping groups, ungrouped categories and pinned child actions', async () => {
    const read = vi.fn<FindingsClient['read']>(async (request) => parseGroupedFindings(await groupedFindingsResponse(request), request));
    setup({ read }, 'grouped');
    const subjects = await screen.findByRole('table', { name: 'Topics findings · Subjects' });
    expect(within(subjects).getByText('Example topic')).toBeTruthy();
    expect(within(subjects).getByText('Second category')).toBeTruthy();
    expect(screen.getAllByText(/Union support: 1 messages · 1 conversations · Complete \/ partial: 1 \/ 0/)).toHaveLength(2);
    expect(screen.getByRole('table', { name: 'Topics findings · Formats café 😀' })).toBeTruthy();
    expect(screen.getByRole('table', { name: 'Mentions findings · Ungrouped categories' })).toBeTruthy();
    expect(screen.getByRole('table', { name: 'Previous Topics findings · Subjects' })).toBeTruthy();
    expect(screen.getByText(/Groups and categories can overlap/)).toBeTruthy();
    const first = store.getState().result;
    if (first?.schema_version !== 'analytics-findings.v5') throw new Error('Grouped view required');
    const pin = `sha256:${first.navigation.policy!.sha256}`;
    fireEvent.click(within(subjects).getByRole('button', { name: 'View sources for Topics: Second category' }));
    await waitFor(() => expect(read).toHaveBeenLastCalledWith(expect.objectContaining({
      category_filter: { task: 'message_topics', category_id: 'synthetic-secondary' },
      expected_navigation_sha256: pin, conversation_ref: null }), expect.any(AbortSignal)));
    await screen.findByText('Selected category: Topics · Second category');
    fireEvent.mouseDown(screen.getByRole('combobox', { name: 'Message direction' }));
    fireEvent.click(screen.getByRole('option', { name: 'Received messages' }));
    await waitFor(() => expect(read).toHaveBeenLastCalledWith(expect.objectContaining({ direction: 'inbound', expected_navigation_sha256: pin }), expect.any(AbortSignal)));
    await screen.findByRole('table', { name: 'Topics findings · Subjects' });
    fireEvent.click(screen.getByRole('button', { name: 'Refresh saved findings' }));
    await waitFor(() => expect(read).toHaveBeenLastCalledWith(expect.objectContaining({ expected_navigation_sha256: null }), expect.any(AbortSignal)));
  });
  it('retains flat category sources when grouping has no declaration', async () => {
    const read = vi.fn<FindingsClient['read']>(async (request) => {
      if (!request.view) return parseFindings(findingsResponse(request), request);
      const value = await groupedFindingsResponse(request);
      value.navigation = { availability: 'not_declared', policy: null, declaration: null, current: [], previous: null };
      return parseGroupedFindings(value, request);
    });
    setup({ read }, 'grouped');
    expect(await screen.findByRole('table', { name: 'Topics findings' })).toBeTruthy();
    expect(screen.getByText(/Declared category groups are unavailable/)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'View sources for Topics: Example topic' })).toBeTruthy();
    await store.actions.read(1);
    expect(read).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole('button', { name: 'Use flat categories' }));
    await waitFor(() => expect(read).toHaveBeenLastCalledWith(expect.not.objectContaining({ view: 'grouped' }), expect.any(AbortSignal)));
    await screen.findByRole('table', { name: 'Topics findings' });
    await act(async () => { await store.actions.read(1); });
    expect(read).toHaveBeenLastCalledWith(expect.objectContaining({ evidence_offset: 1 }), expect.any(AbortSignal));
    expect(read.mock.calls.at(-1)![0].expected_navigation_sha256).toBeUndefined();
  });
  it('keeps the phrase filter focused across delayed evidence reads', async () => {
    setup();
    fireEvent.click(screen.getByRole('button', { name: 'Show phrases' }));
    const button = await screen.findByRole('button', { name: 'Show quotes for item · Row 1' });
    button.focus();
    fireEvent.click(button);
    expect(document.activeElement).toBe(button);
    const reset = await screen.findByRole('button', { name: 'Show all quotes instead of item · Row 1' });
    expect(reset).toBe(button);
    fireEvent.click(reset);
    expect(document.activeElement).toBe(button);
    expect(await screen.findByRole('button', { name: 'Show quotes for item · Row 1' })).toBe(button);
  });
  it('keeps activated literal reads live across direction, conversation and category changes', async () => {
    const { literalApi } = setup();
    expect(literalApi.read).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Show phrases' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Show quotes for item · Row 1' }));
    await screen.findByRole('button', { name: 'Show all quotes' });
    fireEvent.mouseDown(screen.getByRole('combobox', { name: 'Message direction' }));
    fireEvent.click(screen.getByRole('option', { name: 'Received messages' }));
    await waitFor(() => expect(literalApi.read).toHaveBeenLastCalledWith(expect.objectContaining({ direction: 'inbound', subject_id: null, category_id: null,
      row_offset: 0, evidence_offset: 0, expected_normalization_sha256: null }), expect.any(AbortSignal)));
    expect(await screen.findByRole('table', { name: 'Phrases in messages' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Show phrases' })).toBeNull();
    fireEvent.mouseDown(await screen.findByRole('combobox', { name: 'Conversation' }));
    fireEvent.click(screen.getByRole('option', { name: 'Conversation 1 · 7 eligible messages' }));
    await waitFor(() => expect(literalApi.read).toHaveBeenLastCalledWith(expect.objectContaining({ conversation_ref: `c1:${'2'.repeat(64)}` }), expect.any(AbortSignal)));
    await screen.findByRole('table', { name: 'Topics findings' });
    fireEvent.click(screen.getByRole('button', { name: 'View sources for Topics: Example topic' }));
    await waitFor(() => expect(literalApi.read).toHaveBeenLastCalledWith(expect.objectContaining({ conversation_ref: null,
      category_filter: { task: 'message_topics', category_id: 'synthetic-topic' }, row_offset: 0, evidence_offset: 0 }), expect.any(AbortSignal)));
    expect(await screen.findByRole('table', { name: 'Phrases in messages' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Clear category filter' }));
    await waitFor(() => expect(literalApi.read).toHaveBeenLastCalledWith(expect.objectContaining({ category_filter: null }), expect.any(AbortSignal)));
    expect(screen.queryByRole('button', { name: 'Show phrases' })).toBeNull();
  });
  it('selects and clears category sources accessibly while returning to all conversations', async () => {
    const { api } = setup();
    await screen.findByRole('table', { name: 'Topics findings' });
    fireEvent.mouseDown(screen.getByRole('combobox', { name: 'Conversation' }));
    fireEvent.click(screen.getByRole('option', { name: 'Conversation 1 · 7 eligible messages' }));
    await waitFor(() => expect(api.read).toHaveBeenLastCalledWith(expect.objectContaining({ conversation_ref: `c1:${'2'.repeat(64)}` }), expect.any(AbortSignal)));
    fireEvent.click(await screen.findByRole('button', { name: 'Mentions source 1: synthetic-mention (complete)' }));
    await screen.findByRole('dialog', { name: 'Saved message' });
    fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    fireEvent.click(screen.getByRole('button', { name: 'View sources for Topics: Example topic' }));
    expect(screen.queryByRole('dialog')).toBeNull();
    await waitFor(() => expect(api.read).toHaveBeenLastCalledWith(expect.objectContaining({ category_filter: { task: 'message_topics', category_id: 'synthetic-topic' },
      conversation_ref: null, evidence_offset: 0, conversation_offset: 0 }), expect.any(AbortSignal)));
    expect(await screen.findByText('Selected category: Topics · Example topic')).toBeTruthy();
    expect(screen.getByText(/Choosing or clearing a category returns to all conversations/)).toBeTruthy();
    const topics = await screen.findByRole('table', { name: 'Topics findings' });
    expect(within(topics).getByText(/50\s*%/)).toBeTruthy();
    expect(screen.getByRole('table', { name: 'Mentions findings' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: /Mentions source 1:/ })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Clear category filter' }));
    await waitFor(() => expect(api.read).toHaveBeenLastCalledWith(expect.objectContaining({ category_filter: null, conversation_ref: null,
      evidence_offset: 0, conversation_offset: 0 }), expect.any(AbortSignal)));
    expect(screen.queryByText(/Selected category:/)).toBeNull();
    expect(await screen.findByRole('button', { name: 'Mentions source 2: synthetic-mention (complete)' })).toBeTruthy();
  });
  it('shows both tasks with distinct counting units and honest label fallback', async () => {
    const { api } = setup();
    const topics = await screen.findByRole('table', { name: 'Topics findings' });
    const mentions = screen.getByRole('table', { name: 'Mentions findings' });
    expect(screen.getByRole('combobox', { name: 'Conversation' }).textContent).toBe('All conversations');
    expect(within(topics).getByText('Example topic')).toBeTruthy();
    expect(within(mentions).getByText('synthetic-mention')).toBeTruthy();
    expect(within(mentions).getByText('No name is available for this category.')).toBeTruthy();
    expect(within(mentions).getByRole('columnheader', { name: 'Mentions' })).toBeTruthy();
    expect(within(topics).queryByRole('columnheader', { name: 'Mentions' })).toBeNull();
    expect(screen.getAllByText(/Failed: 1 · Unsupported: 1 · Uncertain: 1/)).toHaveLength(2);
    expect(screen.getByText(/Processing was paused when these findings were saved/)).toBeTruthy();
    expect(api.evidence).not.toHaveBeenCalled();
    expect(screen.getByRole('table', { name: 'Previous Topics findings' })).toBeTruthy();
    expect(screen.getAllByText(/No fully read messages in this saved result/)).toHaveLength(2);
    expect(screen.queryByText(/Shares use only the 0 fully read messages/)).toBeNull();
  });
  it('opens only the selected repeated Unicode mention occurrence', async () => {
    const { api } = setup();
    fireEvent.click(await screen.findByRole('button', { name: 'Mentions source 2: synthetic-mention (complete)' }));
    const dialog = await screen.findByRole('dialog', { name: 'Saved message' });
    await waitFor(() => expect(dialog.querySelector('mark')?.textContent).toBe('item'));
    expect(dialog.querySelector('blockquote')?.textContent).toBe(findingsSourceText);
    expect(dialog.querySelector('mark')?.previousSibling?.textContent).toBe('😀 e\u0301 item and ');
    expect(dialog.querySelector('img')).toBeNull();
    expect(api.evidence).toHaveBeenCalledWith(expect.objectContaining({ span: { start: 14, end: 18 } }), expect.any(AbortSignal));
  });
  it('shows unavailable topics without fabricated coverage or absence counts', async () => {
    const { api } = setup({ read: async (request) => parseFindings(findingsSubsetResponse(request), request) });
    const topics = await screen.findByRole('region', { name: 'Topics' });
    expect(within(topics).getByText('Topics are unavailable for this analysis profile.')).toBeTruthy();
    expect(within(topics).queryByText(/Eligible:|Waiting to read|No supported categories/)).toBeNull();
    expect(within(topics).queryByRole('table')).toBeNull();
    expect(screen.queryByRole('table', { name: 'Topics findings' })).toBeNull();
    expect(screen.queryByRole('table', { name: 'Previous Topics findings' })).toBeNull();
    expect(screen.getByRole('table', { name: 'Mentions findings' })).toBeTruthy();
    expect(screen.getByRole('table', { name: 'Previous Mentions findings' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Mentions source 2: synthetic-mention (complete)' }));
    const dialog = await screen.findByRole('dialog', { name: 'Saved message' });
    await waitFor(() => expect(dialog.querySelector('mark')?.textContent).toBe('item'));
    expect(api.evidence).toHaveBeenCalledWith(expect.objectContaining({ span: { start: 14, end: 18 } }), expect.any(AbortSignal));
  });
  it('clears sources and results on account change', async () => {
    const { update } = setup();
    fireEvent.click(await screen.findByRole('button', { name: /Mentions source 1:/ }));
    await within(await screen.findByRole('dialog')).findByText(/^Received · /);
    act(() => update({ ...context(), creatorAccountId: 'other-synthetic-account' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(screen.queryByRole('table')).toBeNull();
  });
  it('requests direction and conversation filters explicitly', async () => {
    const { api } = setup(); await screen.findByRole('table', { name: 'Topics findings' });
    fireEvent.mouseDown(screen.getByRole('combobox', { name: 'Message direction' }));
    fireEvent.click(screen.getByRole('option', { name: 'Received messages' }));
    await waitFor(() => expect(api.read).toHaveBeenLastCalledWith(expect.objectContaining({ direction: 'inbound' }), expect.any(AbortSignal)));
    await screen.findByRole('combobox', { name: 'Conversation' });
    fireEvent.mouseDown(screen.getByRole('combobox', { name: 'Conversation' }));
    fireEvent.click(screen.getByRole('option', { name: 'Conversation 1 · 7 eligible messages' }));
    await waitFor(() => expect(api.read).toHaveBeenLastCalledWith(expect.objectContaining({ conversation_ref: `c1:${'2'.repeat(64)}` }), expect.any(AbortSignal)));
  });
  it('keeps unavailable findings separate from baseline summary', async () => {
    setup({ read: async () => { throw new FindingsClientError('unavailable', 'Text analysis is unavailable for this saved analysis. Other analytics remain available.'); } });
    expect(await screen.findByText('Insights aren’t available right now.')).toBeTruthy();
    expect(screen.queryByRole('table')).toBeNull(); cleanup();
    render(<ThemeProvider theme={theme}><AnalyticsPresentation state={storyBaselineState} dateRange={storyDateRange} onDateRangeChange={() => undefined}
      findings={<div>Profile findings panel</div>} /></ThemeProvider>);
    expect(screen.getByRole('region', { name: 'Topics' })).toBeTruthy();
    fireEvent.click(screen.getByRole('tab', { name: 'Text analysis' }));
    expect(screen.getByText('Profile findings panel')).toBeTruthy();
    expect(screen.queryByRole('region', { name: 'Topics' })).toBeNull();
  });
});

function realtimeInbox() {
  const transport = createBridgeTransportStore();
  const account = context().creatorAccountId;
  const session = { creator_account_id: account, connection_id: 'first', bridge_session_id: 'session',
    negotiated_protocol_version: '2' as const, server_version: 'example' };
  const time = '2026-09-20T12:00:00Z';
  function snapshot(revision = 7) {
    const metric = { value: 0, basis: 'synced_subset' as const, observed_range: { start: null, end: time },
      complete_range: null, sample_size: 0, as_of: time, projection_revision: revision };
    expect(transport.applySnapshot({ creator_account_id: account, generated_at: time, conversations: [], view_revision: revision,
      projection: { ...context().projection, canonical_revision: revision, projected_revision: revision },
      analytics: { total_conversations: metric, total_messages: metric, inbound_messages: metric, outbound_messages: metric },
      coverage: context().coverage, live_freshness: context().liveFreshness })).toBe(true);
  }
  transport.bindAccount(account);
  transport.acceptSession(session);
  snapshot();
  return { transport, snapshot, handshake() {
    transport.markDisconnected(true);
    transport.acceptSession({ ...session, connection_id: 'second' });
  } };
}

it.each(['changed', 'matching', 'expired', 'delta'])('rechecks retained results with a %s snapshot and delayed publication', async mode => {
  const { transport, handshake, snapshot } = realtimeInbox();
  const readPublication = vi.fn().mockResolvedValueOnce(identity).mockImplementation(() => new Promise(() => {}));
  const analytics = createAnalyticsStore({ source: transport, fetchUpdate: async () => analyticsUpdateFixture(),
    readPublication, subscribePublications: () => () => undefined });
  store = createFindingsStore({ read: async request => parseFindings(findingsResponse(request), request),
    evidence: async reference => findingsSource(reference) });
  literalStore = createLiteralsStore({ read: async request => parseLiterals(literalsResponse(request), request),
    evidence: async reference => findingsSource(reference) });
  function Findings() {
    const current = useStore(analytics, value => value.publication);
    return <ThemeProvider theme={theme}><TaskFindings controller={store} literalsController={literalStore}
      transport={transport} baseline={current && baseline} /></ThemeProvider>;
  }
  render(<Findings />);
  try {
    await act(async () => { await analytics.getState().actions.activate(); });
    const table = await screen.findByRole('table', { name: 'Topics findings' });
    fireEvent.click(await screen.findByRole('button', { name: 'Show phrases' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Show quotes for item · Row 1' }));
    await screen.findByRole('button', { name: 'Show all quotes' });
    const reference = literalStore.getState().result!.evidence_page.items[0].reference;
    await act(async () => { await literalStore.actions.openSource(reference); });
    expect(literalStore.getState().source).toBeTruthy();
    expect(screen.getByRole('dialog')).toBeTruthy();
    act(handshake);
    expect(table.isConnected).toBe(true);
    expect(literalStore.getState().source).toBeTruthy();
    expect(readPublication).toHaveBeenCalledTimes(1);
    if (mode === 'delta') {
      const current = transport.getState();
      act(() => {
        expect(transport.applyDelta({ creator_account_id: current.creatorAccountId!, view_revision: current.viewRevision! + 1,
          committed_at: '2026-09-20T12:01:00Z', changes: [{ type: 'coverage.replace', coverage: current.coverage }] })).toBe('gap');
        transport.beginResync();
      });
      expect(transport.getState().readModelState).toBe('resyncing');
      expect(readPublication).toHaveBeenCalledTimes(1);
    }
    const expired = mode === 'expired' || mode === 'delta';
    act(() => { if (expired) transport.endReconnectGrace(); else snapshot(mode === 'changed' ? 8 : 7); });
    if (mode === 'matching') {
      expect(table.isConnected).toBe(true);
      expect(literalStore.getState().source).toBeTruthy();
      expect(screen.getByRole('dialog')).toBeTruthy();
    } else {
      expect(analytics.getState().publication).toBeNull();
      expect(table.isConnected).toBe(false);
      expect(store.getState().result).toBeNull();
      expect(literalStore.getState().result).toBeNull();
      expect(literalStore.getState().source).toBeNull();
    }
    expect(readPublication).toHaveBeenCalledTimes(expired ? 1 : 2);
  } finally { act(() => analytics.getState().actions.deactivate()); }
});

it('replaces an interrupted metrics refresh once after the matching realtime snapshot', async () => {
  vi.useFakeTimers();
  const { transport, handshake, snapshot } = realtimeInbox();
  const fetchUpdate = vi.fn().mockResolvedValueOnce(analyticsUpdateFixture())
    .mockImplementationOnce(() => new Promise(() => {})).mockResolvedValue(analyticsUpdateFixture());
  const analytics = createAnalyticsStore({ source: transport, fetchUpdate,
    readPublication: async () => identity, subscribePublications: () => () => undefined });
  try {
    await analytics.getState().actions.activate();
    void analytics.getState().actions.refresh();
    handshake();
    await vi.advanceTimersByTimeAsync(1500);
    snapshot();
    await vi.advanceTimersByTimeAsync(3000);
    expect(analytics.getState().state.isRefreshing).toBe(false);
    expect(fetchUpdate).toHaveBeenCalledTimes(3);
    transport.markDisconnected(true);
    transport.endReconnectGrace();
    transport.bindAccount('another-synthetic-account');
    expect(analytics.getState().state.data).toBeNull();
  } finally { analytics.getState().actions.deactivate(); vi.useRealTimers(); }
});

it('keeps visible findings through reconnect grace and clears them on expiry', async () => {
  const session = { creator_account_id: context().creatorAccountId, connection_id: 'first', bridge_session_id: 'session',
    negotiated_protocol_version: '2' as const, server_version: 'example' };
  let state: ReturnType<typeof bridgeTransportStore.getState> = { ...context(), session };
  const listeners = new Set<() => void>();
  const transport = { getState: () => state, subscribe: (listener: () => void) => {
    listeners.add(listener);
    return () => { listeners.delete(listener); };
  } };
  const publish = (next: typeof state) => act(() => { state = next; listeners.forEach(listener => listener()); });
  const analytics = createAnalyticsStore({ source: transport, fetchUpdate: async () => analyticsUpdateFixture(),
    readPublication: async () => identity, subscribePublications: () => () => undefined });
  const read = vi.fn(async (request: FindingsRequest) => parseFindings(findingsResponse(request), request));
  store = createFindingsStore({ read, evidence: vi.fn(async reference => findingsSource(reference)) });
  function Findings() {
    const current = useStore(analytics, value => value.publication);
    return <ThemeProvider theme={theme}><TaskFindings controller={store} transport={transport}
      baseline={current && baseline} /></ThemeProvider>;
  }
  render(<Findings />);
  try {
    await act(async () => { await analytics.getState().actions.activate(); });
    const table = await screen.findByRole('table', { name: 'Topics findings' });
    const dropped = { ...state, session: null, connection: 'disconnected' as const, readModelState: 'degraded' as const,
      reconnectGrace: { agent: state.agent, catchupFreshness: state.catchupFreshness } };
    publish(dropped);
    expect(table.isConnected).toBe(true);
    expect(screen.getByRole('button', { name: 'Show phrases' })).toBeTruthy();
    expect(screen.queryByText('Checking insights…')).toBeNull();
    const restored = { ...context(), session: { ...session, connection_id: 'second' } };
    publish({ ...dropped, ...restored, readModelState: 'loading' });
    expect(table.isConnected).toBe(true);
    publish(restored);
    expect(table.isConnected).toBe(true);
    expect(read).toHaveBeenCalledTimes(1);
    publish(dropped);
    publish({ ...dropped, reconnectGrace: undefined });
    expect(table.isConnected).toBe(false);
    expect(screen.getByText('Checking insights…')).toBeTruthy();
  } finally { act(() => analytics.getState().actions.deactivate()); }
});

it('retires held findings immediately when the account changes during grace', async () => {
  const x = setup();
  const table = await screen.findByRole('table', { name: 'Topics findings' });
  const held = { ...context(), reconnectGrace: { agent: null, catchupFreshness: null } };
  act(() => x.update({ ...held, creatorAccountId: 'other-synthetic-account' }));
  expect(table.isConnected).toBe(false);
  expect(store.getState().result).toBeNull();
});

it('waits for the inbox connection and publication before declaring insights unavailable', () => {
  const panel = (connected: boolean, pending: boolean) => <ThemeProvider theme={theme}>
    <TaskFindings baseline={null} publicationPending={pending}
      transport={{ subscribe: () => () => undefined, getState: () => ({ ...context(), connection: connected ? 'connected' : 'connecting' }) }} />
  </ThemeProvider>;
  const view = render(panel(false, false));
  expect(screen.queryByText('Insights aren’t available right now.')).toBeNull();
  expect(screen.getByText('Checking insights…').closest('[aria-live="polite"]')).toBeTruthy();
  view.rerender(panel(true, true));
  expect(screen.getByText('Checking insights…')).toBeTruthy();
  view.rerender(panel(true, false));
  expect(screen.getByText('Insights aren’t available right now.')).toBeTruthy();
});

it('keeps AnalyticsView pending until the automatic publication retry succeeds', async () => {
  const prior = analyticsStore.getState();
  const transport = vi.spyOn(bridgeTransportStore, 'getState').mockReturnValue(context());
  let reads = 0;
  let finish!: (response: Response) => void;
  const retry = new Promise<Response>(resolve => { finish = resolve; });
  const dateRange = { startDate: '2026-09-18', endDate: '2026-09-19' };
  const result = await groupedFindingsResponse({ baseline: findingsScope(identity, dateRange), direction: 'all',
    conversation_ref: null, conversation_offset: 0, conversation_limit: 50, evidence_offset: 0, evidence_limit: 50, view: 'grouped' });
  vi.stubGlobal('fetch', vi.fn(async input => {
    const path = new URL(String(input), location.origin).pathname;
    if (path.endsWith('/publication')) {
      if (++reads === 1) return new Response(null, { status: 500 });
      return retry;
    }
    if (path.endsWith('/full')) return Response.json(analyticsUpdateFixture());
    if (path === FINDINGS) return Response.json(result);
    return new Response(null, { status: 404 });
  }));
  const phases: string[] = [];
  const off = analyticsStore.subscribe(state => phases.push(state.publicationStatus));
  try {
    analyticsStore.setState({ dateRange });
    await act(async () => { await prior.actions.activate(); });
    render(<ThemeProvider theme={theme}><AnalyticsView /></ThemeProvider>);
    fireEvent.click(screen.getByRole('tab', { name: 'Text analysis' }));
    await waitFor(() => expect(reads).toBe(2));
    expect(analyticsStore.getState().publicationStatus).toBe('pending');
    expect(phases).not.toContain('unavailable');
    expect(screen.getByText('Checking insights…')).toBeTruthy();
    expect(screen.queryByText('Insights aren’t available right now.')).toBeNull();
    await act(async () => finish(Response.json({ schema_version: 'analytics-findings-readiness.v1', publication: identity,
      availability: 'available', unavailable_reason: null, processing_mode: 'enabled',
      coverage: [{ task: 'message_topics', availability: 'current', eligible_messages: 1, complete_messages: 1,
        partial_messages: 0, pending_messages: 0, failed_messages: 0, unsupported_messages: 0,
        uncertain_messages: 0, scan_complete: true }] })));
    await waitFor(() => expect(analyticsStore.getState().publicationStatus).toBe('available'));
    await waitFor(() => expect(document.querySelector('[data-journey-state="findings.results"]')).toBeTruthy());
    expect(phases).not.toContain('unavailable');
    expect(reads).toBe(2);
  } finally { off(); cleanup(); prior.actions.deactivate(); analyticsStore.setState(prior); transport.mockRestore(); }
});

it('ends the findings wait on a terminal connection failure', () => {
  const prior = analyticsStore.getState();
  bridgeTransportStore.bindAccount(context().creatorAccountId);
  analyticsStore.setState({ state: storyBaselineState, publication: null, publicationStatus: 'pending' });
  try {
    render(<ThemeProvider theme={theme}><AnalyticsView /></ThemeProvider>);
    fireEvent.click(screen.getByRole('tab', { name: 'Text analysis' }));
    expect(screen.getByText('Checking insights…')).toBeTruthy();
    act(() => bridgeTransportStore.setProtocolError({
      code: 'validation_failed', fatal: true, retryable: false, related_message_id: null, detail: 'Unavailable',
    }));
    expect(screen.queryByText('Checking insights…')).toBeNull();
    expect(screen.getByText('Insights aren’t available right now.')).toBeTruthy();
  } finally { cleanup(); bridgeTransportStore.reset(); analyticsStore.setState(prior); }
});

it.each([true, false])('keeps the findings frame on restart with pending=%s', async pending => {
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ inbox: 'ready', analytics: 'ready' })));
  const stop = startReadiness(vi.fn());
  try {
    await act(async () => {});
    setup(pending ? { read: () => new Promise(() => {}) } : {});
    const frame = pending ? await screen.findByRole('region', { name: 'Insights', busy: true })
      : await screen.findByRole('button', { name: 'Show phrases' });
    if (!pending) frame.focus();
    act(() => recheck('analytics', 'starting'));
    expect(frame.isConnected).toBe(true);
    if (!pending) expect(document.activeElement).toBe(screen.getByText('Getting your analytics ready…'));
  } finally { cleanup(); stop(); }
});
