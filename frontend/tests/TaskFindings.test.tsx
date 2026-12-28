import { webcrypto } from 'node:crypto';

import { ThemeProvider } from '@mui/material/styles';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { useCallback, useState } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useStore } from 'zustand';

import * as questionContract from '../src/analytics/questionContract';
import { AnalyticsClientError } from '../src/analytics';
import { countingLine, countLines } from '../src/analytics/findingsCopy';
import { findingsScope, type FindingsScope } from '../src/analytics/findingsPublication';
import { createFindingsClient, FindingsClientError, type FindingsClient } from '../src/analytics/findingsClient';
import { FindingsContractError, parseFindings, parseGroupedFindings, type FindingsRequest } from '../src/analytics/findingsContract';
import { formatCount } from '../src/analytics/formatAnalytics';
import type { LiteralsClient } from '../src/analytics/literalsClient';
import { parseLiterals } from '../src/analytics/literalsContract';
import { AnalyticsPresentation } from '../src/components/analytics/AnalyticsPresentation';
import { TaskFindings } from '../src/components/analytics/TaskFindings';
import { FINDINGS } from '../src/config/endpoints';
import { acceptReadiness, recheck, startReadiness } from '../src/services/startupReadiness';
import { startWith } from './programFixture';
import { analyticsStore, createAnalyticsStore } from '../src/store/analyticsStore';
import { createFindingsStore, type FindingsStore } from '../src/store/findingsStore';
import { createLiteralsStore, type LiteralsStore } from '../src/store/literalsStore';
import { bridgeTransportStore, createBridgeTransportStore } from '../src/store/transportStore';
import { identity, findingsBaselineFixture as baseline, findingsResponse, findingsFilteredResponse, findingsSource, findingsSourceText, findingsSubsetResponse, groupedFindingsResponse, topicStory } from '../src/story-only/findingsFixtures';
import { storyBaselineState, storyDateRange } from '../src/story-only/analyticsFixtures';
import { literalsResponse } from '../src/story-only/literalsFixtures';
import { theme } from '../src/theme';
import AnalyticsView from '../src/views/AnalyticsView';
import { analyticsUpdateFixture } from './analyticsFixture';
import { context } from './questionFixture';
import { announcements, pass } from './renewal';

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
  it.each(['ready', 'error'])('uses only one findings slot when the opening read ends in %s', async outcome => {
    let finish!: () => void;
    const pending = new Promise<void>(resolve => { finish = resolve; });
    const read = vi.fn<FindingsClient['read']>(async request => {
      if (request.direction === 'inbound') {
        await pending;
        if (outcome === 'error') throw new FindingsClientError('error', 'Read failed');
      }
      return parseFindings(findingsResponse(request), request);
    });
    setup({ read });
    await waitFor(() => expect(read).toHaveBeenCalledOnce());
    const both = screen.getByRole('radio', { name: 'Both' });
    fireEvent.click(both);
    expect(both.getAttribute('aria-checked')).toBe('true');
    expect(screen.getByText('Checking insights…')).toBeTruthy();
    expect(read.mock.calls[0][1]?.aborted).toBe(false);
    expect(read).toHaveBeenCalledOnce();

    await act(async () => { finish(); await pending; });
    await waitFor(() => expect(store.getState().result?.direction).toBe('all'));
    expect(read.mock.calls.map(([request]) => request.direction)).toEqual(['inbound', 'all']);
    expect(store.getState().result?.processing_mode).toBe('paused');
    expect(store.getState().firstInsight).toBe(true);
  });

  it('moves focus on every arrow and reads only the last choice', async () => {
    let finish!: () => void;
    const read = vi.fn<FindingsClient['read']>(async request => {
      if (request.direction === 'inbound') await new Promise<void>(resolve => { finish = resolve; });
      return parseFindings(findingsResponse(request), request);
    });
    setup({ read });
    await waitFor(() => expect(read).toHaveBeenCalledOnce());
    screen.getByRole('radio', { name: 'Fans' }).focus();
    for (const [key, name] of [['ArrowDown', 'You'], ['ArrowUp', 'Fans'], ['ArrowLeft', 'Both'], ['ArrowRight', 'Fans'], ['ArrowDown', 'You']]) {
      expect(fireEvent.keyDown(document.activeElement!, { key })).toBe(false);
      expect(document.activeElement).toBe(screen.getByRole('radio', { name, checked: true }));
      expect(screen.getAllByRole('radio').filter(button => button.tabIndex === 0)).toEqual([document.activeElement]);
    }
    expect(read.mock.calls[0][1]?.aborted).toBe(false);
    finish();
    await waitFor(() => expect(store.getState().result?.direction).toBe('outbound'));
    expect(read.mock.calls.map(([request]) => request.direction)).toEqual(['inbound', 'outbound']);
  });

  it('shows a refresh and hides retained topics when the direction changes', async () => {
    let finish!: () => void;
    const read = vi.fn<FindingsClient['read']>(async request => {
      if (request.baseline === replacement && request.direction === 'inbound') {
        await new Promise<void>(resolve => { finish = resolve; });
      }
      return parseFindings(findingsResponse(request), request);
    });
    const h = setup({ read });
    const topics = await screen.findByRole('list', { name: 'Most common topics' });
    h.rerender(replacement);
    await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
    expect(topics.isConnected).toBe(true);
    expect(screen.getByText('Checking insights…')).toBeTruthy();
    fireEvent.click(screen.getByRole('radio', { name: 'Both' }));
    expect(topics.isConnected).toBe(false);
    expect(screen.queryByRole('list')).toBeNull();
    expect(read.mock.calls[1][1]?.aborted).toBe(false);
    finish();
    await waitFor(() => expect(store.getState().result?.direction).toBe('all'));
    expect(screen.queryByText('Checking insights…')).toBeNull();
  });

  it('never shows topics from a different direction under the selected label', async () => {
    setup();
    await screen.findByRole('list', { name: 'Most common topics' });
    const fans = store.getState().result;
    fireEvent.click(screen.getByRole('radio', { name: 'Both' }));
    await waitFor(() => expect(store.getState().result?.direction).toBe('all'));
    act(() => store.setState({ status: 'loading', result: null, retained: fans }));
    expect(screen.queryByRole('list', { name: 'Most common topics' })).toBeNull();
    expect(screen.getByText('Checking insights…')).toBeTruthy();
  });

  it('drops the queued choice when the panel closes', async () => {
    let finish!: () => void;
    const pending = new Promise<void>(resolve => { finish = resolve; });
    const read = vi.fn<FindingsClient['read']>(async request => {
      await pending;
      return parseFindings(findingsResponse(request), request);
    });
    const h = setup({ read });
    await waitFor(() => expect(read).toHaveBeenCalledOnce());
    fireEvent.click(screen.getByRole('radio', { name: 'Both' }));
    expect(screen.getByRole('radio', { name: 'Both', checked: true })).toBeTruthy();
    h.rendered.unmount();
    expect(read.mock.calls[0][1]?.aborted).toBe(true);
    await act(async () => { finish(); await pending; });
    expect(read).toHaveBeenCalledOnce();
    expect(store.getState().result).toBeNull();
  });

  it.each(['building', 'error'] as const)('ends the panel at the first %s card until results arrive', async status => {
    const read = vi.fn<FindingsClient['read']>(async request => {
      if (request.direction === 'inbound') throw new FindingsClientError(status, '');
      return parseFindings(findingsResponse(request), request);
    });
    vi.useFakeTimers();
    try {
      setup({ read });
      await act(async () => vi.waitFor(() => expect(read).toHaveBeenCalledOnce()));
      if (status === 'error') {
        expect(store.getState().status).toBe('loading');
        await act(async () => vi.advanceTimersByTimeAsync(12000));
      }
      expect(store.getState().status).toBe(status);
    } finally { vi.useRealTimers(); }
    expect(screen.queryByText('Phrases in messages')).toBeNull();
    fireEvent.click(screen.getByRole('radio', { name: 'Both' }));
    expect(await screen.findByRole('button', { name: 'Show phrases' })).toBeTruthy();
  });

  it.each(['report_publication_changed', 'report_selection_changed', 'report_canonical_changed'])(
    'keeps Both for the next topic when %s overtakes the direction read', async code => {
      const changed = createFindingsClient({ fetcher: async () => Response.json({
        detail: { code, availability: code === 'report_publication_changed' ? 'unavailable' : 'building' },
      }, { status: 503 }) });
      const read = vi.fn<FindingsClient['read']>(async (request, signal) => {
        if (request.baseline.publication_id === baseline.publication_id && request.direction === 'all') return changed.read(request, signal);
        return parseFindings(request.category_filter ? findingsFilteredResponse(request) : findingsResponse(request), request);
      });
      const h = setup({ read });
      await screen.findByRole('button', { name: /^Example topic/ });
      fireEvent.click(screen.getByRole('radio', { name: 'Both' }));
      await waitFor(() => expect(store.getState().status).toBe('building'));
      expect(store.getState().result).toBeNull();
      h.rerender({ ...baseline, publication_id: '1123456789ab4def8123456789abcdef', publication_revision: 3 });
      fireEvent.click(await screen.findByRole('button', { name: /^Example topic/ }));
      await waitFor(() => expect(store.getState().result?.category_filter).toBeTruthy());
      expect(store.getState().result?.direction).toBe('all');
      expect(read.mock.calls.map(([r]) => r.direction)).toEqual(['inbound', 'all', 'all', 'all']);
    });

  it('restores the displayed direction and waits for a manual retry', async () => {
    let fail = true;
    const read = vi.fn<FindingsClient['read']>(async request => {
      if (request.direction === 'all' && fail) throw new FindingsClientError('error', '');
      return parseFindings(findingsResponse(request), request);
    });
    setup({ read });
    const topics = await screen.findByRole('list', { name: 'Most common topics' });
    const phrases = screen.getByRole('button', { name: 'Show phrases' });
    const fans = screen.getByRole('radio', { name: 'Fans' });
    fans.focus();
    fireEvent.keyDown(fans, { key: 'ArrowLeft' });
    const retry = await screen.findByRole('button', { name: 'Try again' });
    expect(screen.getByRole('radio', { checked: true })).toBe(fans);
    expect(document.activeElement).toBe(fans);
    expect(screen.getByRole('list', { name: 'Most common topics' })).toBe(topics);
    expect(screen.getByRole('button', { name: 'Show phrases' })).toBe(phrases);
    expect(retry.closest('[role="status"]')?.textContent).toContain('Both');
    expect(read).toHaveBeenCalledTimes(2);
    fail = false;
    fireEvent.click(retry);
    await waitFor(() => expect(store.getState().result?.direction).toBe('all'));
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
    expect(read.mock.calls.map(([r]) => r.direction)).toEqual(['inbound', 'all', 'all']);
  });

  it('restores the summary if a direction fails while a topic is opening', async () => {
    let finish!: () => void;
    const read = vi.fn<FindingsClient['read']>(async request => {
      if (request.direction === 'all') throw new FindingsClientError('error', '');
      if (request.category_filter) await new Promise<void>(resolve => { finish = resolve; });
      return parseFindings(request.category_filter ? findingsFilteredResponse(request) : findingsResponse(request), request);
    });
    setup({ read });
    const topic = await screen.findByRole('button', { name: /^Example topic/ });
    const summary = store.getState().result;
    fireEvent.click(topic);
    await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
    fireEvent.click(screen.getByRole('radio', { name: 'Both' }));
    expect(read).toHaveBeenCalledTimes(2);
    finish();
    await waitFor(() => expect(read).toHaveBeenCalledTimes(3));
    await screen.findByRole('button', { name: 'Try again' });
    expect(screen.getByRole('radio', { checked: true }).textContent).toBe('Fans');
    expect(store.getState().result).toBe(summary);
    expect(screen.getByRole('button', { name: /^Example topic/ })).toBe(topic);
    expect(topic.getAttribute('aria-pressed')).toBe('false');
    expect(screen.queryByRole('heading', { name: /^Messages about/ })).toBeNull();
    expect(screen.getByRole('button', { name: 'Show phrases' })).toBeTruthy();
    expect(read.mock.calls.map(([r]) => r.direction)).toEqual(['inbound', 'inbound', 'all']);
    fireEvent.click(topic);
    await waitFor(() => expect(read).toHaveBeenCalledTimes(4));
    finish();
    expect(await screen.findByRole('button', { name: /^Open the message from/ })).toBeTruthy();
  });

  it('keeps retry next to the switch and out of the way of later controls', async () => {
    setup({ read: async request => {
      if (request.direction === 'all') throw new FindingsClientError('error', '');
      return parseFindings(findingsResponse(request), request);
    } });
    const topics = await screen.findByRole('button', { name: 'See all topics' });
    const group = screen.getByRole('radiogroup', { name: 'Messages from' });
    const intro = group.closest('[data-reserved-region="findings-intro"]')!;
    const slot = intro.querySelector('[role="status"]');
    fireEvent.click(screen.getByRole('radio', { name: 'Both' }));
    const retry = await screen.findByRole('button', { name: 'Try again' });
    expect(retry.closest('[role="status"]')).toBe(slot);
    expect(getComputedStyle(slot!).position).not.toBe('fixed');
    expect(retry.compareDocumentPosition(topics) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('opens phrases for the chosen direction during a findings read', async () => {
    let finish!: () => void;
    const { literalApi } = setup({ read: async request => {
      if (request.direction === 'all') await new Promise<void>(resolve => { finish = resolve; });
      return parseFindings(findingsResponse(request), request);
    } });
    const phrases = await screen.findByRole('button', { name: 'Show phrases' });
    fireEvent.click(screen.getByRole('radio', { name: 'Both' }));
    fireEvent.click(phrases);
    await waitFor(() => expect(literalApi.read).toHaveBeenCalledOnce());
    expect(vi.mocked(literalApi.read).mock.calls[0][0].direction).toBe('all');
    expect(phrases.closest('[inert]')).toBeNull();
    await screen.findByRole('table', { name: 'Phrases in messages' });
    expect(store.getState().status).toBe('loading');
    finish();
    await waitFor(() => expect(store.getState().status).toBe('ready'));
    expect(literalApi.read).toHaveBeenCalledOnce();
  });

  it('keeps Close usable without showing the previous messages during a direction change', async () => {
    let finish!: () => void;
    const { api } = setup({ read: vi.fn(async request => {
      if (request.direction === 'all') await new Promise<void>(resolve => { finish = resolve; });
      return parseFindings(request.category_filter ? findingsFilteredResponse(request) : findingsResponse(request), request);
    }) });
    fireEvent.click(await screen.findByRole('button', { name: /^Example topic/ }));
    await screen.findByRole('button', { name: /^Open the message from/ });
    fireEvent.click(screen.getByRole('radio', { name: 'Both' }));
    await waitFor(() => expect(api.read).toHaveBeenCalledTimes(3));
    expect(screen.queryByRole('button', { name: /^Open the message from/ })).toBeNull();
    const close = screen.getByRole('button', { name: 'Close messages about Example topic' });
    expect(close.closest('[inert]')).toBeNull();
    fireEvent.click(close);
    expect(screen.queryByRole('heading', { name: /^Messages about/ })).toBeNull();
    finish();
    await waitFor(() => expect(api.read).toHaveBeenCalledTimes(4));
    finish();
    await waitFor(() => expect(store.getState().result?.direction).toBe('all'));
    expect(store.getState().result?.category_filter).toBeNull();
  });

  it.each([
    ['reading', 412, 'Reading'], ['paused', 412, 'Paused'], ['partly', 1180, 'Partly read'],
  ] as const)('keeps the %s status alongside the count at 320 px with double text', async (scenario, count, word) => {
    setup({ read: async request => parseGroupedFindings(await topicStory(request, scenario), request) }, 'grouped');
    const card = await screen.findByRole('region', { name: 'Your first insights are ready' });
    const line = card.querySelector<HTMLElement>('[data-visual="counting-line"]')!;
    expect(line.textContent).toContain(formatCount(count) + ' of ' + formatCount(1284));
    const label = within(line).getByText(word);
    expect(label.closest('[hidden], [aria-hidden="true"]')).toBeNull();
    expect(line.textContent).not.toMatch(/Enabled|Partial/i);
    const rules = Array.from(document.styleSheets).flatMap(sheet => Array.from(sheet.cssRules));
    const styles = (element: Element) => rules.filter(rule =>
      Array.from(element.classList).some(name => rule.cssText.includes('.' + name + ' '))).map(rule => rule.cssText).join(' ');
    expect(styles(label)).not.toMatch(/clip(-path)?:|display:\s*none|visibility:\s*hidden|font-size:\s*0[; ]/);
    const icon = label.parentElement!.querySelector('svg')!;
    expect(styles(icon)).toMatch(/font-size:\s*[\d.]+(?:r?em)\b/);
    expect(styles(icon)).not.toMatch(/font-size:\s*\d+px/);
  });

  it.each(['normal', 'reading', 'partly', 'paused'])('explains the %s count and reading status from the same control', async scenario => {
    setup({ read: async request => parseGroupedFindings(await topicStory(request, scenario), request) }, 'grouped');
    const button = await screen.findByRole('button', { name: 'How this is counted' });
    const result = store.getState().result!;
    const basis = countingLine(result, result.tasks[0])!;
    button.focus();
    fireEvent.click(button);
    const dialog = await screen.findByRole('dialog', { name: 'How this is counted' });
    expect(dialog.textContent).toContain(basis.text);
    if (basis.status) expect(dialog.textContent).toContain(basis.status);
    fireEvent.keyDown(dialog, { key: 'Escape' });
    await waitFor(() => expect(document.activeElement).toBe(button));
  });

  it('updates the reading status after the count and its control on pause and resume', async () => {
    const h = setup({ read: async request => parseGroupedFindings(
      await topicStory(request, request.baseline === replacement ? 'paused' : 'reading'), request,
    ) }, 'grouped');
    const link = await screen.findByRole('button', { name: 'How this is counted' });
    const row = screen.getByRole('button', { name: /^Custom requests/ });
    const phrases = screen.getByRole('button', { name: 'Show phrases' });
    for (const scope of [replacement, baseline]) {
      h.rerender(scope);
      await waitFor(() => expect(store.getState().result?.publication.publication_id).toBe(scope.publication_id));
      const status = screen.getByText(scope === replacement ? /Reading was paused/ : /To pause reading/);
      expect(link.compareDocumentPosition(status) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
      expect(screen.getByRole('button', { name: /^Custom requests/ })).toBe(row);
      expect(screen.getByRole('button', { name: 'Show phrases' })).toBe(phrases);
    }
  });

  it('shows both complete topic names before either is opened', async () => {
    const prefix = 'Questions about planning a photography session and arranging a booking for ';
    setup({ read: async request => {
      const result = await parseGroupedFindings(await topicStory(request, 'tie'), request);
      result.tasks[0].rows[0].display_label = prefix + 'weekdays';
      result.tasks[0].rows[1].display_label = prefix + 'weekends';
      return result;
    } }, 'grouped');
    for (const ending of ['weekdays', 'weekends']) {
      const label = await screen.findByText(prefix + ending);
      expect(getComputedStyle(label).overflow).not.toBe('hidden');
      expect(label.closest('button')).toBeTruthy();
    }
  });

  it('keeps the accepted topic page when a different direction fails', async () => {
    const read = vi.fn<FindingsClient['read']>(async request => {
      if (request.direction === 'outbound' && request.category_filter) throw new FindingsClientError('error', '');
      return parseFindings(request.category_filter ? findingsFilteredResponse(request) : findingsResponse(request), request);
    });
    setup({ read });
    fireEvent.click(await screen.findByRole('button', { name: /^Example topic/ }));
    const message = await screen.findByRole('button', { name: /^Open the message from/ });
    const page = store.getState().result;
    fireEvent.click(screen.getByRole('radio', { name: 'You' }));
    await screen.findByRole('button', { name: 'Try again' });
    expect(screen.getByRole('radio', { name: 'Fans', checked: true })).toBeTruthy();
    expect(store.getState().result).toBe(page);
    expect(message.isConnected).toBe(true);
    fireEvent.click(message);
    expect(await screen.findByRole('dialog')).toBeTruthy();
  });

  it('does not restore a choice from an invalidated publication', async () => {
    let release!: () => void;
    const hold = new Promise<void>(resolve => { release = resolve; });
    const h = setup({ read: async request => {
      if (request.direction === 'inbound') return findingsResponse(request);
      await hold;
      throw new FindingsClientError('error', '');
    } });
    await screen.findByRole('list', { name: 'Most common topics' });
    fireEvent.click(screen.getByRole('radio', { name: 'Both' }));
    vi.useFakeTimers();
    try {
      h.rerender(replacement);
      await act(async () => release());
      await act(async () => vi.advanceTimersByTimeAsync(12500));
    } finally { vi.useRealTimers(); }
    await screen.findByText('Insights aren’t available right now. The app keeps trying.');
    expect(screen.queryByRole('list')).toBeNull();
    expect(screen.queryByText('Phrases in messages')).toBeNull();
  });

  it('shows no first value before admitted saved evidence', async () => {
    let release!: () => void;
    const pending = new Promise<void>((resolve) => { release = resolve; });
    setup({ read: async request => {
      await pending;
      return parseFindings(pricingFinding(request), request);
    } });
    await waitFor(() => expect(store.getState().status).toBe('loading'));
    const loading = screen.getByRole('region', { name: 'Insights', busy: true });
    expect(screen.queryByText('Phrases in messages')).toBeNull();
    expect(loading.querySelectorAll('.MuiSkeleton-root')).toHaveLength(9);
    expect(within(loading).queryByText('Loading saved text analysis…')).toBeNull();
    expect(within(loading).queryByRole('progressbar')).toBeNull();
    expect(within(loading).queryByText(/fully read|\d\s*%|updates by itself/)).toBeNull();
    expect(screen.queryByText('Your first insights are ready')).toBeNull();
    expect(screen.queryByRole('button', { name: 'See all topics' })).toBeNull();
    await act(async () => { release(); await pending; });
    expect(await screen.findByRole('heading', { name: 'Your first insights are ready' })).toBeTruthy();
  });

  it.each([
    ['normal', 'Fans talk most about Custom requests', 'Based on 1,284 messages from fans.'],
    ['partly', 'Fans talk most about Custom requests', 'Based on 1,180 of 1,284 messages from fans.'],
    ['reading', 'So far, fans talk most about Custom requests', 'Based on 412 of 1,284 messages from fans.'],
    ['scanning', 'So far, fans talk most about Custom requests', 'Based on the 412 messages from fans read so far.'],
    ['paused', 'So far, fans talk most about Custom requests', 'Reading was paused. To read the rest, go to Settings.'],
    ['waiting', 'No topics yet', '38 messages from fans are waiting to be read.'],
    ['empty', 'No topics found in these messages', 'Based on 38 messages from fans.'],
    ['none', 'No results from fans for these dates', ''],
    ['unread', 'These messages couldn’t be read in full', 'None of the 38 messages from fans could be read in full.'],
    ['long', 'What your fans talk about', 'Custom content requests, pricing details'],
    ['unnamed', 'What your fans talk about', 'Unnamed topic'],
    ['one', 'Fans talk most about Custom requests', 'All from one conversation'],
    ['tie', 'What your fans talk about', 'Based on 1,284 messages from fans.'],
  ])('renders the %s state with one visible answer', async (scenario, title, detail) => {
    setup({ read: async request => parseGroupedFindings(await topicStory(request, scenario), request) }, 'grouped');
    const heading = await screen.findByRole('heading', { name: title });
    const card = heading.closest('section')!;
    expect(card.closest('[data-journey-state="findings.results"]')).toBeTruthy();
    expect(card.closest('[data-journey-state="findings.controls"]')).toBeTruthy();
    const visible = card.cloneNode(true) as HTMLElement;
    visible.querySelectorAll('[aria-hidden="true"]').forEach(node => node.remove());
    expect(visible.textContent).toContain(detail.replace('1,180', formatCount(1180)).replace('1,284', formatCount(1284)));
    expect(visible.textContent).not.toMatch(/saved|findings|category|source|eligible|profile|window|fully read|;/i);
    for (const task of store.getState().result!.tasks) {
      const [total, ...parts] = countLines(task);
      expect(parts.reduce((sum, item) => sum + item.count, 0)).toBe(total.count);
    }
    const action = within(card).queryByRole('button', { name: 'See all topics' });
    expect(Boolean(action)).toBe(!['waiting', 'none', 'unread'].includes(scenario));
    if (scenario === 'waiting') expect(screen.queryByText('Phrases in messages')).toBeNull();
    if (scenario === 'normal') {
      const row = within(card).getByRole('button', { name: 'Custom requests 24% of messages, up from 18%.' });
      expect(getComputedStyle(row.querySelector('[data-visual="finding-bar"]')!).width).toMatch(/^24[.]14/);
      fireEvent.click(row);
      expect(await screen.findByText(/310 messages in 42 conversations[.] Up from 18%/)).toBeTruthy();
      await waitFor(() => expect(screen.getAllByRole('button', { name: /^Open the message from/ })).toHaveLength(10));
    }
    if (scenario === 'empty') {
      fireEvent.click(action!);
      const dialog = within(screen.getByRole('dialog'));
      expect(dialog.getByText('Didn’t come up')).toBeTruthy();
      expect(dialog.getByText('Custom requests').closest('button')).toBeNull();
    }
  });

  it.each(['unbounded_window', 'zero_width_window', 'window_out_of_range'] as const)('explains %s only in the count popover', async reason => {
    setup({ read: async request => {
      const response = findingsResponse(request);
      response.comparison = { ...response.comparison, tasks: [], requested_window: null, effective_window: null,
        availability: 'unavailable', unavailable_reason: reason };
      return response;
    } });
    const button = await screen.findByRole('button', { name: 'How this is counted' });
    button.focus();
    fireEvent.click(button);
    const dialog = screen.getByRole('dialog', { name: 'How this is counted' });
    expect(dialog.textContent).toContain(reason === 'unbounded_window' ? 'a start and an end date' :
      reason === 'zero_width_window' ? 'a longer date range' : 'start too early');
    fireEvent.keyDown(dialog, { key: 'Escape' });
    await waitFor(() => expect(document.activeElement).toBe(button));
  });

  it('distinguishes a first not-ready read from failure', async () => {
    setup({ read: async () => { throw new FindingsClientError('building', ''); } });
    expect((await screen.findByText('Your topics aren’t ready yet.')).closest('[data-journey-state="findings.unavailable"]')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
  });


  it('12 says the basis once without duplicate sizing text', async () => {
    setup();
    const card = await screen.findByRole('region', { name: 'Your first insights are ready' });
    const copy = within(card);
    expect(copy.getByRole('heading', { name: 'So far, fans talk most about Example topic' })).toBeTruthy();
    expect(copy.getByRole('button', { name: 'Example topic 50% of messages.' })).toBeTruthy();
    const basis = card.querySelector('[data-visual="counting-line"]')!;
    expect(basis.closest('[aria-hidden="true"]')).toBeNull();
    expect(basis.textContent).toContain('Based on 2 of 7 messages from fans.');
    expect(getComputedStyle(basis).visibility).toBe('visible');
    expect(card.textContent?.match(/Based on /g)).toHaveLength(1);
    expect(card.querySelector('[title]')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
  });

  it('keeps disclaimers, counters and data tables off both reading surfaces', async () => {
    setup();
    const card = await screen.findByRole('region', { name: 'Your first insights are ready' });
    fireEvent.click(within(card).getByRole('button', { name: 'See all topics' }));
    for (const surface of [card, await screen.findByRole('dialog', { name: 'All topics' })]) {
      expect(surface.querySelector('table, [role="table"], dl, [role="grid"]')).toBeNull();
      expect(surface.textContent).not.toMatch(/A missing result|doesn’t mean|won’t run analysis|Eligible:|Complete:|Partial:|Pending:|Uncertain:|Failed:|counter|saved|findings|category|source|profile|window|fully read|;/i);
      expect(surface.querySelectorAll('[data-visual="finding-bar"]').length).toBeGreaterThan(0);
    }
  });

  it('shows both tasks with distinct counting units and honest label fallback', async () => {
    setup();
    fireEvent.click(await screen.findByRole('button', { name: 'See all topics' }));
    const dialog = within(await screen.findByRole('dialog', { name: 'All topics' }));
    const option = dialog.getByRole('radio', { name: 'Mentions' });
    fireEvent.click(option);
    expect(option.getAttribute('aria-checked')).toBe('true');
    fireEvent.click(dialog.getByRole('button', { name: /Unnamed mention synthetic-mention/ }));
    const heading = await screen.findByRole('heading', { name: 'Messages that mention Unnamed mention' });
    await waitFor(() => expect(document.activeElement).toBe(heading));
    expect(await screen.findByText('2 mentions in 1 message.')).toBeTruthy();
    expect(await screen.findByText('Same message')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /Close messages about/ }));
    expect(document.activeElement).toBe(screen.getByRole('button', { name: 'See all topics' }));
  });

  it('filters grouped rows, opens counts on top and restores keyboard focus in order', async () => {
    setup({ read: async request => parseGroupedFindings(await groupedFindingsResponse(request), request) }, 'grouped');
    const trigger = await screen.findByRole('button', { name: 'See all topics' });
    trigger.focus();
    fireEvent.click(trigger);
    const dialog = await screen.findByRole('dialog', { name: 'All topics' });
    const content = within(dialog);
    expect(content.getByRole('radiogroup', { name: 'Show' })).toBeTruthy();
    const group = content.getByRole('radio', { name: /Formats/ });
    fireEvent.click(group);
    expect(content.getByText('50% of messages are about at least one of these.')).toBeTruthy();
    expect(content.queryByRole('button', { name: /^Example topic/ })).toBeNull();
    const link = content.getByRole('button', { name: 'How this is counted' });
    link.focus();
    fireEvent.click(link);
    const pop = await screen.findByRole('dialog', { name: 'How this is counted' });
    expect(within(pop).getByText('Read in full')).toBeTruthy();
    expect(parseFloat(getComputedStyle(within(pop).getByRole('button', { name: 'Close' })).minHeight)).toBeGreaterThanOrEqual(40);
    fireEvent.keyDown(pop, { key: 'Escape' });
    await waitFor(() => expect(document.activeElement).toBe(link));
    fireEvent.keyDown(dialog, { key: 'Escape' });
    await waitFor(() => expect(document.activeElement).toBe(trigger));
    fireEvent.click(trigger);
    const reopened = await screen.findByRole('dialog', { name: 'All topics' });
    fireEvent.click(within(reopened).getByRole('button', { name: /^Second category/ }));
    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('heading', { name: 'Messages about Second category' })));
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('reads the plain list before rendering when groups are not declared', async () => {
    let finish!: () => void;
    const pending = new Promise<void>(resolve => { finish = resolve; });
    const read = vi.fn<FindingsClient['read']>(async request => {
      const result = findingsResponse(request);
      if (request.view) return { ...result, view: 'grouped', navigation: { availability: 'not_declared',
        policy: null, declaration: null, current: [], previous: null } };
      await pending;
      return request.category_filter ? findingsFilteredResponse(request) : result;
    });
    setup({ read }, 'grouped');
    await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
    expect(screen.queryByRole('heading', { name: 'Your first insights are ready' })).toBeNull();
    finish();
    fireEvent.click(await screen.findByRole('button', { name: /^Example topic/ }));
    await screen.findByRole('button', { name: /Open the message from/ });
    expect(read.mock.calls.map(([r]) => r.view)).toEqual(['grouped', undefined, undefined]);
    expect(read.mock.calls.every(([r]) => r.evidence_limit === 10 && r.conversation_ref === null)).toBe(true);
  });

  it('keeps the card during message loads, failures and retries, and returns focus on close', async () => {
    let attempt = 0;
    const { api } = setup({ read: vi.fn(async request => {
      if (!request.category_filter) return findingsResponse(request);
      if (++attempt <= 3) throw new Error('test');
      return findingsFilteredResponse(request);
    }) });
    const row = await screen.findByRole('button', { name: /^Example topic/ });
    const card = row.closest('section');
    const account = vi.spyOn(questionContract, 'expectedAccountRef').mockResolvedValue(baseline.account_ref);
    vi.useFakeTimers();
    try {
      fireEvent.click(row);
      expect(document.activeElement).toBe(screen.getByRole('heading', { name: 'Messages about Example topic' }));
      expect(screen.getAllByTestId('message-placeholder')).toHaveLength(10);
      await act(async () => vi.advanceTimersByTimeAsync(12000));
      expect(attempt).toBe(3);
    } finally { vi.useRealTimers(); account.mockRestore(); }
    await screen.findByText('We couldn’t open these messages.');
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await screen.findByRole('button', { name: /Open the message from/ });
    expect(api.read).toHaveBeenCalledTimes(5);
    expect(card?.isConnected).toBe(true);
    const close = screen.getByRole('button', { name: 'Close messages about Example topic' });
    expect(parseFloat(getComputedStyle(close).minHeight)).toBeGreaterThanOrEqual(40);
    fireEvent.click(close);
    expect(document.activeElement).toBe(row);
    expect(row.getAttribute('aria-pressed')).toBe('false');
  });

  const replacement = { ...baseline, publication_id: '1123456789ab4def8123456789abcdef', publication_revision: 3 };

  it('F2-1 does not retarget a focused message button when the publication changes', async () => {
    const h = setup();
    fireEvent.click(await screen.findByRole('button', { name: /^Example topic/ }));
    const old = await screen.findByRole('button', { name: /^Open the message from/ });
    old.focus();
    expect(document.activeElement).toBe(old);
    h.rerender(replacement);
    await waitFor(() => expect(store.getState().result?.publication.publication_id).toBe(replacement.publication_id));
    fireEvent.click(old);
    expect(h.api.evidence).not.toHaveBeenCalled();
    expect(old.isConnected).toBe(false);
    fireEvent.click(screen.getByRole('button', { name: /^Open the message from/ }));
    expect(h.api.evidence).toHaveBeenCalledWith(expect.objectContaining({ report_publication: replacement.publication_id }), expect.any(AbortSignal));
  });

  it('F2-1 preserves focus on the same occurrence when two spans exchange positions', async () => {
    const h = setup();
    fireEvent.click(await screen.findByRole('button', { name: 'See all topics' }));
    fireEvent.click(screen.getByRole('radio', { name: 'Mentions' }));
    fireEvent.click(screen.getByRole('button', { name: /Unnamed mention synthetic-mention/ }));
    const buttons = await screen.findAllByRole('button', { name: /^Open the message from/ });
    const result = store.getState().result!;
    buttons[0].focus();
    const page = result.evidence_page;
    act(() => store.setState({ result: { ...result, evidence_page: { ...page, items: [...page.items].reverse() } } }));
    expect(document.activeElement).toBe(buttons[0]);
    fireEvent.click(buttons[0]);
    expect(h.api.evidence).toHaveBeenCalledWith(page.items[0].reference, expect.any(AbortSignal));
  });

  it('F2-2 drops counts and links when the selected page refuses an invalidated publication', async () => {
    const client = createFindingsClient({ fetcher: async () => Response.json({
      detail: { code: 'analytics_projection_building' },
    }, { status: 503 }) });
    setup({ read: async (request, signal) => request.category_filter ? client.read(request, signal) : findingsResponse(request) });
    fireEvent.click(await screen.findByRole('button', { name: /^Example topic 50%/ }));
    await waitFor(() => expect(store.getState().status).toBe('building'));
    expect(screen.queryByRole('button', { name: /^Example topic/ })).toBeNull();
    expect(screen.getByText('Your topics aren’t ready yet.')).toBeTruthy();
    expect(store.getState().retained).toBeNull();
    expect(screen.queryByText('We couldn’t open these messages.')).toBeNull();
  });

  it('F2-3 replaces 50% with the verified 25% while its messages are still pending', async () => {
    let finish!: () => void;
    const pending = new Promise<void>(resolve => { finish = resolve; });
    const requested = vi.fn();
    const h = setup({ read: async request => {
      const result = request.category_filter ? findingsFilteredResponse(request) : findingsResponse(request);
      if (request.baseline.publication_id === replacement.publication_id) {
        const task = result.tasks[0];
        task.complete_messages = 4;
        task.eligible_messages = 9;
        task.rows[0].share_of_complete_messages = 0.25;
        if (request.category_filter) { requested(); await pending; }
      }
      return parseFindings(result, request);
    } });
    const topic = await screen.findByRole('button', { name: /^Example topic 50%/ });
    fireEvent.click(topic);
    await screen.findByRole('button', { name: /^Open the message from/ });
    const old = store.getState().result!.evidence_page.items[0].reference;
    h.rerender(replacement);
    await waitFor(() => expect(requested).toHaveBeenCalledOnce());
    expect(screen.getByRole('button', { name: /^Example topic/ }).textContent).toContain('25%');
    expect(topic.isConnected).toBe(true);
    expect(screen.queryByText('No messages to show.')).toBeNull();
    expect(screen.getAllByTestId('message-placeholder')).toHaveLength(10);
    await act(async () => { await store.actions.openSource(old); });
    expect(h.api.evidence).not.toHaveBeenCalled();
    finish();
    await screen.findByRole('button', { name: /^Open the message from/ });
    expect(store.getState().result?.publication.publication_id).toBe(replacement.publication_id);
  });

  it('F2-4 shows a pending list when a topic is chosen during publication replacement', async () => {
    let finish!: () => void;
    const pending = new Promise<void>(resolve => { finish = resolve; });
    const h = setup({ read: async request => {
      if (request.baseline.publication_id === replacement.publication_id) await pending;
      return request.category_filter ? findingsFilteredResponse(request) : findingsResponse(request);
    } });
    const topic = await screen.findByRole('button', { name: /^Example topic/ });
    h.rerender(replacement);
    fireEvent.click(topic);
    expect(screen.getByText('1 message.')).toBeTruthy();
    expect(screen.queryByText('No messages to show.')).toBeNull();
    expect(screen.getAllByTestId('message-placeholder')).toHaveLength(10);
    const panel = screen.getByRole('region', { name: 'Messages about Example topic' });
    expect(within(panel).getByRole('status').textContent).toBe('Opening messages…');
    finish();
    await screen.findByRole('button', { name: /^Open the message from/ });
    expect(screen.queryByTestId('message-placeholder')).toBeNull();
  });


  it('keeps the page across publication, refuses old quotes and falls back when the page goes away', async () => {
    const read = vi.fn<FindingsClient['read']>(async request => {
      const result = request.category_filter ? findingsFilteredResponse({ ...request, evidence_offset: 0 }) : findingsResponse(request);
      const offset = request.evidence_offset;
      const total = request.baseline.publication_revision === 4 ? 1 : 21;
      const row = result.tasks[0].rows[0];
      row.display_label = 'Example topic';
      row.occurrences = row.supporting_messages = total;
      const input = result.evidence_page.items[0];
      result.evidence_page = { offset, total, limit: 10, has_more: offset + 10 < total,
        items: Array.from({ length: Math.min(10, total - offset) }, (_, index) => ({ ...input,
          reference: { ...input.reference, sent_at: new Date(1700000000000 + (index + offset) * 60000).toISOString() } })) };
      return result;
    });
    const h = setup({ read });
    const row = await screen.findByRole('button', { name: /^Example topic/ });
    fireEvent.click(row);
    const next = await screen.findByRole('button', { name: 'Next messages' });
    expect(parseFloat(getComputedStyle(next).minHeight)).toBeGreaterThanOrEqual(40);
    fireEvent.click(next);
    expect(screen.getAllByTestId('message-placeholder')).toHaveLength(10);
    expect(next.isConnected).toBe(true);
    await screen.findByText('11–20 of 21');
    const old = store.getState().result!.evidence_page.items[0].reference;
    const pub = (n: number) => ({ ...baseline, publication_id: n + baseline.publication_id.slice(1), publication_revision: n });
    h.rerender(pub(3));
    expect(document.querySelector('[data-visual="findings-summary"][aria-busy], [data-testid="message-placeholder"]')).toBeNull();
    await act(async () => { await store.actions.openSource(old); });
    expect(h.api.evidence).not.toHaveBeenCalled();
    await waitFor(() => expect(store.getState().result?.publication.publication_revision).toBe(3));
    expect(store.getState().result?.evidence_page.offset).toBe(10);
    h.rerender(pub(4));
    await waitFor(() => expect(store.getState().result?.publication.publication_revision).toBe(4));
    expect(store.getState().result?.evidence_page.offset).toBe(0);
    expect(row.isConnected).toBe(true);
  });

  it('plays the glow and bar arrival once across visits and windows within the same owner', async () => {
    const h = setup();
    const first = await screen.findByRole('region', { name: 'Your first insights are ready' });
    expect(first.style.backgroundImage || getComputedStyle(first).backgroundImage).toContain('surface-glow');
    expect(getComputedStyle(first.querySelector<HTMLElement>('[data-visual="finding-bar"]')!).animation).toContain('240ms');
    h.rendered.unmount();
    const revisit = h.revisit();
    await screen.findByRole('list', { name: 'Most common topics' });
    const later = screen.getByRole('region', { name: 'Insights' });
    expect(getComputedStyle(later).backgroundImage).not.toContain('surface-glow');
    expect(getComputedStyle(later.querySelector<HTMLElement>('[data-visual="finding-bar"]')!).animation).not.toContain('240ms');
    revisit.rerender(<ThemeProvider theme={theme}><TaskFindings baseline={{ ...baseline, requested_window: {
      ...baseline.requested_window, end: '2026-09-20T23:59:59.999Z' } }} controller={store}
      literalsController={literalStore} transport={h.transport} /></ThemeProvider>);
    await screen.findByRole('list', { name: 'Most common topics' });
    expect(store.getState().result?.requested_window.end).toBe('2026-09-20T23:59:59.999Z');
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

  it('ends the retries of a read that succeeds, in the state as well', async () => {
    let fail = true;
    const read = vi.fn(async (request: FindingsRequest) => {
      if (fail) throw new FindingsClientError('error', '');
      return parseFindings(findingsResponse(request), request);
    });
    vi.useFakeTimers();
    try {
      setup({ read });
      await act(async () => vi.advanceTimersByTimeAsync(12000));
      expect(store.getState().retrying).toBe(true);
      expect(screen.getByText('Insights aren’t available right now. The app keeps trying.')).toBeTruthy();
      fail = false;
      await act(async () => vi.advanceTimersByTimeAsync(30000));
      expect(store.getState()).toMatchObject({ status: 'ready', retrying: false });
      expect(screen.queryByText(/Insights aren’t available/)).toBeNull();
    } finally { vi.useRealTimers(); }
  });

  it.each([true, false])('has no button while the lookup of the saved analysis repeats by itself: %s', repeating => {
    render(<ThemeProvider theme={theme}><TaskFindings baseline={null} publicationFailed={repeating}
      transport={{ subscribe: () => () => undefined, getState: () => ({ ...context(), connection: 'connected' as const }) }} /></ThemeProvider>);
    expect(screen.getByText('Insights aren’t available right now.' + (repeating ? ' The app keeps trying.' : ''))).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
  });

  it('says that the app keeps trying, without a button, while it repeats a failed first read', async () => {
    let fail: Error = new FindingsClientError('error', 'Text analysis results could not be loaded.');
    const read = vi.fn(async () => { throw fail; });
    vi.useFakeTimers();
    try {
      setup({ read });
      await act(async () => vi.waitFor(() => expect(read).toHaveBeenCalledOnce()));
      expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
      await act(async () => vi.advanceTimersByTimeAsync(12000));
      expect(screen.getByText('Insights aren’t available right now. The app keeps trying.')).toBeTruthy();
      const card = screen.getByRole('region', { name: 'Insights' });
      expect(card.getAttribute('data-composition')).toBe('first-value');
      const status = within(card).getByRole('status');
      expect(status.getAttribute('data-tone')).toBe('attention');
      expect(status.querySelector('svg')).toBeTruthy();
      expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
      // The sentence and the button stand in the middle of the held space, under the card's heading.
      const middle = status.parentElement!;
      expect(getComputedStyle(middle)).toMatchObject({ display: 'grid', placeContent: 'center', justifyItems: 'center', flexGrow: '1' });
      expect(getComputedStyle(middle.parentElement!)).toMatchObject({ display: 'flex', flexDirection: 'column' });
      // A failure that the app does not repeat ends the retries, and the button comes.
      const reads = read.mock.calls.length;
      fail = new FindingsContractError('Read failed');
      await act(async () => vi.advanceTimersByTimeAsync(30000));
      expect(read.mock.calls.length).toBeGreaterThan(reads);
      expect(screen.getByText('Insights aren’t available right now.')).toBeTruthy();
      expect(screen.getByRole('button', { name: 'Try again' })).toBeTruthy();
    } finally { vi.useRealTimers(); }
  });

  it.each(['building', 'failed', 'pending', 'failed twice', 'contract'])('times publication recovery independently when the initial outcome is %s', async initial => {
    vi.useFakeTimers();
    const pending = Promise.withResolvers<never>();
    const error = initial === 'building' ? new FindingsClientError('building', 'Pending')
      : initial === 'contract' ? new FindingsContractError() : new Error('offline');
    const readPublication = vi.fn().mockResolvedValue(identity);
    if (initial === 'pending') readPublication.mockReturnValueOnce(pending.promise);
    else readPublication.mockRejectedValueOnce(error);
    if (initial === 'failed twice') readPublication.mockRejectedValueOnce(error);
    const fetchUpdate = vi.fn().mockRejectedValueOnce(new AnalyticsClientError({
      status: 503, code: 'analytics_projection_building', message: 'Building', availability: 'building', retryable: true,
    })).mockResolvedValue(analyticsUpdateFixture());
    const analytics = createAnalyticsStore({ source: { getState: context, subscribe: () => () => undefined }, fetchUpdate, readPublication });
    try {
      await analytics.getState().actions.activate();
      expect(analytics.getState().state).toMatchObject({ status: 'building', data: null });
      await vi.advanceTimersByTimeAsync(2000);
      if (initial === 'pending') {
        expect(readPublication).toHaveBeenCalledOnce();
        pending.reject(error);
        await vi.advanceTimersByTimeAsync(2000);
      }
      expect(fetchUpdate).toHaveBeenCalledTimes(2);
      if (initial === 'failed twice') {
        expect(analytics.getState().publicationStatus).toBe('pending');
        await vi.advanceTimersByTimeAsync(4000);
      }
      expect(analytics.getState().publication).toEqual(initial === 'contract' ? null : identity);
      await analytics.getState().actions.refresh();
      await vi.advanceTimersByTimeAsync(30000);
      expect(readPublication).toHaveBeenCalledTimes(initial === 'contract' ? 1 : initial === 'failed twice' ? 3 : 2);
    } finally { analytics.getState().actions.deactivate(); vi.useRealTimers(); }
  });

  it('shows first saved insights through the analytics entry and keeps them seen when revisiting', async () => {
    const previous = analyticsStore.getState();
    const transport = vi.spyOn(bridgeTransportStore, 'getState').mockReturnValue(context());
    const dateRange = { startDate: '2026-09-18', endDate: '2026-09-19' };
    const accepted = { ...storyBaselineState, data: { ...storyBaselineState.data!,
      accountRef: baseline.account_ref, sourceRevision: baseline.source_revision } };
    const request: FindingsRequest = {
      baseline: findingsScope(identity, dateRange), direction: 'inbound', conversation_ref: null,
      conversation_offset: 0, conversation_limit: 50, evidence_offset: 0, evidence_limit: 10, view: 'grouped',
    };
    const response = await groupedFindingsResponse(request);
    const fetcher = vi.fn(async (url: string) => url.startsWith(FINDINGS)
      ? Response.json(response) : Response.json({}, { status: 503 }));
    vi.stubGlobal('fetch', fetcher);
    analyticsStore.setState({ state: accepted, dateRange, publication: identity });
    try {
      const firstVisit = render(<ThemeProvider theme={theme}><AnalyticsView /></ThemeProvider>);
      fireEvent.click(screen.getByRole('tab', { name: 'Topics' }));
      expect(await screen.findByRole('region', { name: 'Your first insights are ready' })).toBeTruthy();
      firstVisit.unmount();
      render(<ThemeProvider theme={theme}><AnalyticsView /></ThemeProvider>);
      fireEvent.click(screen.getByRole('tab', { name: 'Topics' }));
      expect(await screen.findByRole('region', { name: 'Insights', exact: true })).toBeTruthy();
      expect(fetcher.mock.calls.filter(([url]) => url.startsWith(FINDINGS))).toHaveLength(2);
    } finally {
      cleanup();
      analyticsStore.setState(previous);
      transport.mockRestore();
    }
  });

  it('keeps the topics and phrases during an ordinary findings update', async () => {
    const h = setup();
    const topics = await screen.findByRole('list', { name: 'Most common topics' });
    fireEvent.click(await screen.findByRole('button', { name: 'Show phrases' }));
    const phrases = await screen.findByRole('table', { name: 'Phrases in messages' });
    h.rerender(replacement);
    expect(topics.isConnected).toBe(true);
    expect(phrases.isConnected).toBe(true);
    await waitFor(() => expect(literalStore.getState().result?.publication.publication_id).toBe(replacement.publication_id));
  });

  it('displays a newly published saved finding without another message or refresh click', async () => {
    const nextBaseline = { ...baseline, publication_revision: 3, publication_id: '1123456789ab4def8123456789abcdef' };
    const refresh = vi.fn(async () => {});
    const read = vi.fn<FindingsClient['read']>(async request => {
      if (request.baseline.publication_revision === baseline.publication_revision) {
        throw new FindingsClientError('building', 'Your topics aren’t ready yet.');
      }
      return parseFindings(findingsResponse(request), request);
    });
    const h = setup({ read }, null, refresh);
    const status = await screen.findByText('Your topics aren’t ready yet.');
    const card = within(screen.getByRole('region', { name: 'Insights', exact: true }));
    expect(card.getByRole('status').contains(status)).toBe(true);
    expect(card.queryByRole('progressbar')).toBeNull();
    expect(card.queryByText(/\d\s*%|fully read|updates by itself|being updated|tries again/i)).toBeNull();
    expect(status.closest('[data-visual="findings-summary"]')?.querySelector('[data-visual="finding-bar"]')).toBeNull();
    expect(screen.queryByRole('list', { name: 'Most common topics' })).toBeNull();
    expect(screen.queryByText('Your first insights are on the way')).toBeNull();
    h.rerender(nextBaseline);
    const table = await screen.findByRole('list', { name: 'Most common topics' });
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
    await screen.findByRole('list', { name: 'Most common topics' });
    act(() => store.setState({ result: null, status: 'error' }));
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(refreshBaseline).toHaveBeenCalledTimes(1);
    expect(read).toHaveBeenCalledTimes(1);
    await act(async () => { release(); await pending; });
    await screen.findByRole('list', { name: 'Most common topics' });
    expect(store.getState().result?.publication.publication_revision).toBe(nextBaseline.publication_revision);
    expect(read.mock.calls.slice(1).every(([request]) => request.baseline.publication_revision === nextBaseline.publication_revision)).toBe(true);
  });
  it('reloads an unchanged baseline after one explicit refresh and blocks repeated clicks', async () => {
    let release!: () => void;
    const pending = new Promise<void>((resolve) => { release = resolve; });
    const refreshBaseline = vi.fn(() => pending);
    const { api } = setup({}, null, refreshBaseline);
    await screen.findByRole('list', { name: 'Most common topics' });
    act(() => store.setState({ result: null, status: 'error' }));
    const button = screen.getByRole('button', { name: 'Try again' });
    fireEvent.click(button);
    expect((button as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(button);
    expect(refreshBaseline).toHaveBeenCalledTimes(1);
    expect(api.read).toHaveBeenCalledTimes(1);
    await act(async () => { release(); await pending; });
    await waitFor(() => expect(api.read).toHaveBeenCalledTimes(2));
    await screen.findByRole('list', { name: 'Most common topics' });
    expect(api.read).toHaveBeenLastCalledWith(expect.objectContaining({ baseline }), expect.any(AbortSignal));
  });
  it('does not reload the previous baseline when its refresh rejects', async () => {
    const refreshBaseline = vi.fn(async () => { throw new Error('Unavailable'); });
    const { api } = setup({}, null, refreshBaseline);
    await screen.findByRole('list', { name: 'Most common topics' });
    act(() => store.setState({ result: null, status: 'error' }));
    const button = screen.getByRole('button', { name: 'Try again' });
    fireEvent.click(button);
    await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(false));
    expect(refreshBaseline).toHaveBeenCalledTimes(1);
    expect(api.read).toHaveBeenCalledTimes(1);
    expect(screen.getByText('Insights aren’t available right now.')).toBeTruthy();
  });
  it('releases a failed refresh subscription before accepting another explicit refresh', async () => {
    const refreshBaseline = vi.fn(async () => {});
    const x = setup({}, null, refreshBaseline);
    await screen.findByRole('list', { name: 'Most common topics' });
    act(() => store.setState({ result: null, status: 'error' }));
    const subscribe = vi.spyOn(x.transport, 'subscribe').mockImplementationOnce(() => {
      throw new Error('Unavailable');
    });
    const button = screen.getByRole('button', { name: 'Try again' });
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
    await screen.findByRole('list', { name: 'Most common topics' });
    act(() => store.setState({ result: null, status: 'error' }));
    const original = x.transport.subscribe;
    vi.spyOn(x.transport, 'subscribe').mockImplementationOnce(listener => {
      const unsubscribe = original(listener);
      return () => { unsubscribe(); throw new Error('Unavailable'); };
    });
    const button = screen.getByRole('button', { name: 'Try again' });
    fireEvent.click(button);
    await waitFor(() => expect(x.api.read).toHaveBeenCalledTimes(2));
    await screen.findByRole('list', { name: 'Most common topics' });
    act(() => store.setState({ result: null, status: 'error' }));
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await waitFor(() => expect(x.api.read).toHaveBeenCalledTimes(3));
    expect(refreshBaseline).toHaveBeenCalledTimes(2);
  });
  it('discards a pending baseline-refresh continuation after unmount', async () => {
    let release!: () => void;
    const pending = new Promise<void>((resolve) => { release = resolve; });
    const x = setup({}, null, () => pending);
    await screen.findByRole('list', { name: 'Most common topics' });
    act(() => store.setState({ result: null, status: 'error' }));
    const reload = vi.spyOn(store.actions, 'reload');
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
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
      await screen.findByRole('list', { name: 'Most common topics' });
    act(() => store.setState({ result: null, status: 'error' }));
      const reload = vi.spyOn(store.actions, 'reload');
      fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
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
        fireEvent.click(screen.getByRole('radio', { name: 'You' }));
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
  it('keeps the phrase filter focused across delayed evidence reads', async () => {
    setup();
    fireEvent.click(await screen.findByRole('button', { name: 'Show phrases' }));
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
  it('keeps activated literal reads live across direction and category changes', async () => {
    const { literalApi } = setup();
    expect(literalApi.read).not.toHaveBeenCalled();
    fireEvent.click(await screen.findByRole('button', { name: 'Show phrases' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Show quotes for item · Row 1' }));
    await screen.findByRole('button', { name: 'Show all quotes' });
    fireEvent.click(screen.getByRole('radio', { name: 'You' }));
    await waitFor(() => expect(literalApi.read).toHaveBeenLastCalledWith(expect.objectContaining({ direction: 'outbound', subject_id: null, category_id: null,
      row_offset: 0, evidence_offset: 0, expected_normalization_sha256: null }), expect.any(AbortSignal)));
    expect(await screen.findByRole('table', { name: 'Phrases in messages' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Show phrases' })).toBeNull();
    fireEvent.click(await screen.findByRole('button', { name: /^Example topic/ }));
    await waitFor(() => expect(literalApi.read).toHaveBeenLastCalledWith(expect.objectContaining({ conversation_ref: null,
      category_filter: { task: 'message_topics', category_id: 'synthetic-topic' }, row_offset: 0, evidence_offset: 0 }), expect.any(AbortSignal)));
    expect(await screen.findByRole('table', { name: 'Phrases in messages' })).toBeTruthy();
    const close = screen.getByRole('button', { name: 'Close messages about Example topic' });
    expect(parseFloat(getComputedStyle(close).minHeight)).toBeGreaterThanOrEqual(40);
    fireEvent.click(close);
    await waitFor(() => expect(literalApi.read).toHaveBeenLastCalledWith(expect.objectContaining({ category_filter: null }), expect.any(AbortSignal)));
    expect(screen.queryByRole('button', { name: 'Show phrases' })).toBeNull();
  });
  it('opens only the selected repeated Unicode mention occurrence', async () => {
    const { api } = setup();
    fireEvent.click(await screen.findByRole('button', { name: 'See all topics' }));
    fireEvent.click(await screen.findByRole('radio', { name: 'Mentions' }));
    fireEvent.click(screen.getByRole('button', { name: /Unnamed mention synthetic-mention/ }));
    fireEvent.click((await screen.findAllByRole('button', { name: /Open the message from/ }))[1]);
    const dialog = await screen.findByRole('dialog', { name: 'Riley Morgan' });
    await waitFor(() => expect(dialog.querySelector('mark')?.textContent).toBe('item'));
    expect(dialog.querySelector('[role=article] p')?.textContent).toBe(findingsSourceText.replace('<img>', ''));
    expect(dialog.querySelector('mark')?.previousSibling?.textContent).toBe('😀 e\u0301 item and ');
    expect(dialog.querySelector('img')).toBeNull();
    expect(api.evidence).toHaveBeenCalledWith(expect.objectContaining({ span: { start: 14, end: 18 } }), expect.any(AbortSignal));
  });
  it('uses the mentions list without a task switch when topics are absent', async () => {
    setup({ read: async request => parseFindings(findingsSubsetResponse(request), request) });
    fireEvent.click(await screen.findByRole('button', { name: 'See all mentions' }));
    const dialog = await screen.findByRole('dialog', { name: 'All mentions' });
    expect(within(dialog).queryByRole('radiogroup', { name: 'Show' })).toBeNull();
  });
  it('clears sources and results on account change', async () => {
    const { update } = setup();
    fireEvent.click(await screen.findByRole('button', { name: /^Example topic/ }));
    fireEvent.click(await screen.findByRole('button', { name: /Open the message from/ }));
    await within(await screen.findByRole('dialog')).findByRole('article', { name: 'Inbound message' });
    act(() => update({ ...context(), creatorAccountId: 'other-synthetic-account' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(screen.queryByRole('table')).toBeNull();
  });
  it('keeps unavailable findings separate from baseline summary', async () => {
    setup({ read: async () => { throw new FindingsClientError('unavailable', 'Text analysis is unavailable for this saved analysis. Other analytics remain available.'); } });
    expect(await screen.findByText('Insights aren’t available right now.')).toBeTruthy();
    expect(screen.queryByRole('table')).toBeNull(); cleanup();
    render(<ThemeProvider theme={theme}><AnalyticsPresentation state={storyBaselineState} dateRange={storyDateRange} onDateRangeChange={() => undefined}
      findings={<div>Profile findings panel</div>} /></ThemeProvider>);
    expect(screen.getByRole('region', { name: 'Topics' })).toBeTruthy();
    fireEvent.click(screen.getByRole('tab', { name: 'Topics' }));
    expect(screen.getByText('Profile findings panel')).toBeTruthy();
    expect(screen.queryByRole('region', { name: 'Topics' })).toBeNull();
  });
});

function realtimeInbox() {
  const transport = createBridgeTransportStore();
  const account = context().creatorAccountId;
  const session = { creator_account_id: account, binding: 'scope', connection_id: 'first', bridge_session_id: 'session',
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

it.each(['changed', 'matching', 'expired', 'delta', 'removed'])('rechecks retained results with a %s snapshot and delayed publication', async mode => {
  const { transport, handshake, snapshot } = realtimeInbox();
  const stop = startReadiness(vi.fn(), 'scope');
  const state = { binding: 'scope', inbox: 'ready' as const, findings: 'ready' as const, analytics: 'ready' as const };
  acceptReadiness({ ...state, removals: 0 });
  const readPublication = vi.fn().mockResolvedValueOnce(identity).mockImplementation(() => new Promise(() => {}));
  const analytics = createAnalyticsStore({ source: transport, fetchUpdate: async () => analyticsUpdateFixture(),
    readPublication });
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
    const table = await screen.findByRole('list', { name: 'Most common topics' });
    fireEvent.click(await screen.findByRole('button', { name: 'Show phrases' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Show quotes for item · Row 1' }));
    await screen.findByRole('button', { name: 'Show all quotes' });
    const reference = literalStore.getState().result!.evidence_page.items[0].reference;
    await act(async () => { await literalStore.actions.openSource(reference); });
    expect(literalStore.getState().source).toBeTruthy();
    expect(screen.getByRole('dialog')).toBeTruthy();
    vi.useFakeTimers();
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
    act(() => {
      if (mode === 'removed') acceptReadiness({ ...state, removals: 1, removed_since: 1 });
      if (expired) vi.advanceTimersByTime(3000); else snapshot(mode === 'matching' ? 7 : 8);
    });
    // Only the program's publication marker triggers another read. A snapshot revision alone does not.
    expect(readPublication).toHaveBeenCalledTimes(1);
    if (mode !== 'removed') {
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
  } finally { vi.useRealTimers(); act(() => analytics.getState().actions.deactivate()); stop(); }
});

it('replaces an interrupted metrics refresh once after the matching realtime snapshot', async () => {
  vi.useFakeTimers();
  const { transport, handshake, snapshot } = realtimeInbox();
  const fetchUpdate = vi.fn().mockResolvedValueOnce(analyticsUpdateFixture())
    .mockImplementationOnce(() => new Promise(() => {})).mockResolvedValue(analyticsUpdateFixture());
  const analytics = createAnalyticsStore({ source: transport, fetchUpdate,
    readPublication: async () => identity });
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
    vi.advanceTimersByTime(3000);
    transport.bindAccount('another-synthetic-account');
    expect(analytics.getState().state.data).toBeNull();
  } finally { analytics.getState().actions.deactivate(); vi.useRealTimers(); }
});

it('keeps visible findings through reconnect grace and after it', async () => {
  const session = { creator_account_id: context().creatorAccountId, binding: 'scope', connection_id: 'first', bridge_session_id: 'session',
    negotiated_protocol_version: '2' as const, server_version: 'example' };
  let state: ReturnType<typeof bridgeTransportStore.getState> = { ...context(), session };
  const listeners = new Set<() => void>();
  const transport = { getState: () => state, subscribe: (listener: () => void) => {
    listeners.add(listener);
    return () => { listeners.delete(listener); };
  } };
  const publish = (next: typeof state) => act(() => { state = next; listeners.forEach(listener => listener()); });
  const analytics = createAnalyticsStore({ source: transport, fetchUpdate: async () => analyticsUpdateFixture(),
    readPublication: async () => identity });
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
    const table = await screen.findByRole('list', { name: 'Most common topics' });
    const dropped = { ...state, connection: 'reconnecting' as const, readModelState: 'degraded' as const,
      reconnectGrace: true as const };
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
    expect(table.isConnected).toBe(true);
    expect(screen.queryByText('Checking insights…')).toBeNull();
    publish({ ...dropped, session: null, creatorAccountId: null, connection: 'error' });
    expect(table.isConnected).toBe(false);
  } finally { act(() => analytics.getState().actions.deactivate()); }
});

it('retires held findings immediately when the account changes during grace', async () => {
  const x = setup();
  const table = await screen.findByRole('list', { name: 'Most common topics' });
  const held = { ...context(), reconnectGrace: true as const };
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
  const result = await groupedFindingsResponse({ baseline: findingsScope(identity, dateRange), direction: 'inbound',
    conversation_ref: null, conversation_offset: 0, conversation_limit: 50, evidence_offset: 0, evidence_limit: 10, view: 'grouped' });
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
    vi.useFakeTimers();
    try {
      await act(async () => { await prior.actions.activate(); });
      await act(async () => vi.advanceTimersByTimeAsync(2000));
    } finally { vi.useRealTimers(); }
    render(<ThemeProvider theme={theme}><AnalyticsView /></ThemeProvider>);
    fireEvent.click(screen.getByRole('tab', { name: 'Topics' }));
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
    fireEvent.click(screen.getByRole('tab', { name: 'Topics' }));
    expect(screen.getByText('Checking insights…')).toBeTruthy();
    act(() => bridgeTransportStore.setProtocolError({
      code: 'validation_failed', fatal: true, retryable: false, related_message_id: null, detail: 'Unavailable',
    }));
    expect(screen.queryByText('Checking insights…')).toBeNull();
    expect(screen.getByText('Insights aren’t available right now.')).toBeTruthy();
  } finally { cleanup(); bridgeTransportStore.reset(); analyticsStore.setState(prior); }
});

it.each([true, false])('keeps the findings frame on restart with pending=%s', async pending => {
  const stop = startWith();
  try {
    await act(async () => {});
    setup(pending ? { read: () => new Promise(() => {}) } : {});
    const frame = pending ? await screen.findByRole('region', { name: 'Insights', busy: true })
      : await screen.findByRole('button', { name: 'Show phrases' });
    if (!pending) frame.focus();
    act(() => recheck('findings', 'starting'));
    expect(frame.isConnected).toBe(true);
    if (!pending) {
      expect(document.activeElement).toBe(frame);
      expect(screen.queryByText('Getting your analytics ready…')).toBeNull();
      expect(store.getState()).toMatchObject({ result: null, retained: null, source: null });
    }
  } finally { cleanup(); stop(); }
});

it.each(['See all topics', 'How this is counted'])('keeps %s focused and inactive while the topics are renewed', async name => {
  vi.stubGlobal('fetch', vi.fn(() => new Promise(() => {})));
  const stop = startReadiness(vi.fn(), 'scope');
  const publish = (findings: 'ready' | 'starting') => acceptReadiness({ binding: 'scope', inbox: 'ready', findings, analytics: 'starting' });
  publish('ready');
  const heard = announcements();
  try {
    setup();
    const button = await screen.findByRole('button', { name });
    expect(button.getAttribute('aria-disabled')).not.toBe('true');
    button.focus();
    heard.said.length = 0;
    vi.useFakeTimers();
    act(() => { publish('starting'); });
    expect(button.getAttribute('aria-disabled')).toBe('true');
    fireEvent.click(button);
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(document.activeElement).toBe(button);
    await pass(1900);
    expect(screen.queryByText('Checking insights…')).toBeNull();
    expect(heard.said).toEqual([]);
    await pass(100);
    expect(screen.getByText('Checking insights…')).toBeTruthy();
    await pass(28_000);
    act(() => { publish('ready'); });
    await pass(1000);
    expect(button.getAttribute('aria-disabled')).not.toBe('true');
    expect(screen.queryByText('Checking insights…')).toBeNull();
    expect(document.activeElement).toBe(button);
    expect(heard.said).toHaveLength(1);
  } finally { vi.useRealTimers(); heard.stop(); cleanup(); stop(); }
});

it('keeps the loading shapes under an error, so the card holds its size', async () => {
  setup({ read: vi.fn().mockRejectedValue(new FindingsContractError('Read failed')) });
  const shapes = screen.getByRole('region', { name: 'Insights', busy: true }).querySelectorAll('.MuiSkeleton-root').length;
  expect(shapes).toBeGreaterThan(5);
  const title = await screen.findByText('Insights aren’t available right now.');
  const reserve = title.closest('[data-journey-state="findings.unavailable"]')!.querySelector('[aria-hidden="true"]:has(.MuiSkeleton-root)')!;
  expect(getComputedStyle(reserve).visibility).toBe('hidden');
  expect(reserve.contains(title)).toBe(false);
  expect(reserve.querySelectorAll('.MuiSkeleton-root')).toHaveLength(shapes);
});

it('uses only the shared clock to end a reconnect grace period', () => {
  expect(createBridgeTransportStore()).not.toHaveProperty('endReconnectGrace');
});

it('keeps the count dialog open while clearing the old counts', async () => {
  const stop = startWith();
  try {
    await act(async () => {});
    setup();
    fireEvent.click(await screen.findByRole('button', { name: 'How this is counted' }));
    const dialog = await screen.findByRole('dialog', { name: 'How this is counted' });
    const close = within(dialog).getByRole('button', { name: 'Close' });
    close.focus();
    expect(dialog.querySelector('dd')).toBeTruthy();
    act(() => recheck('findings', 'starting'));
    expect(close.isConnected).toBe(true);
    expect(document.activeElement).toBe(close);
    expect(dialog.querySelector('dd')).toBeNull();
    expect(document.querySelector('[data-visual="finding-bar"]')).toBeNull();
  } finally { cleanup(); stop(); }
});

it.each([
  ['the count', 'How this is counted'],
  ['all topics', 'See all topics'],
])('takes the dialog with %s away under a failure and brings it back after it', async (_, name) => {
  const stop = startWith();
  try {
    await act(async () => {});
    setup();
    const opener = await screen.findByRole('button', { name });
    opener.focus();
    fireEvent.click(opener);
    const dialog = await screen.findByRole('dialog');
    const counts = dialog.textContent;
    act(() => recheck('findings', 'starting'));
    act(() => recheck('findings', 'unavailable'));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(opener.closest('[inert]')).toBeTruthy();
    expect(document.activeElement!.contains(screen.getByRole('alert'))).toBe(true);
    act(() => recheck('findings', 'starting'));
    act(() => stop.push());
    await waitFor(() => expect(screen.getByRole('dialog').textContent).toBe(counts));
    await waitFor(() => expect(screen.getByRole('dialog').contains(document.activeElement)).toBe(true));
  } finally { cleanup(); stop(); }
});

it('puts the focus back on the topic that had it before a failure', async () => {
  const stop = startWith();
  try {
    await act(async () => {});
    setup();
    const topic = await screen.findByRole('button', { name: /^Example topic/ });
    const name = topic.textContent;
    topic.focus();
    act(() => recheck('findings', 'starting'));
    act(() => recheck('findings', 'unavailable'));
    expect(document.activeElement!.contains(screen.getByRole('alert'))).toBe(true);
    act(() => recheck('findings', 'starting'));
    act(() => stop.push());
    await waitFor(() => expect([document.activeElement!.tagName, document.activeElement!.textContent]).toEqual(['BUTTON', name]));
  } finally { cleanup(); stop(); }
});

it.each(['topics', 'phrases'])('keeps an open %s quote through a publication', async kind => {
  const x = setup();
  const phrases = kind === 'phrases';
  fireEvent.click(await screen.findByRole('button', { name: phrases ? 'Show phrases' : /^Example topic/ }));
  fireEvent.click((await screen.findAllByRole('button', { name: phrases ? /^Quote 1:/ : /^Open the message from/ }))[0]);
  const quote = await screen.findByRole('article', { name: 'Inbound message' });
  const current = phrases ? literalStore : store;
  const next = { ...baseline, publication_id: '1123456789ab4def8123456789abcdef', publication_revision: 3 };
  vi.useFakeTimers();
  try {
    x.rerender(next);
    expect(screen.getByRole('article', { name: 'Inbound message' })).toBe(quote);
    await act(async () => vi.advanceTimersByTimeAsync(1));
  } finally { vi.useRealTimers(); }
  await waitFor(() => expect(current.getState().source?.reference).toMatchObject({ report_publication: next.publication_id }));
  expect(screen.getByRole('article', { name: 'Inbound message' }).textContent).toBe(quote.textContent);
});
