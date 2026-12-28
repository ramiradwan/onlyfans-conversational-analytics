import { webcrypto } from 'node:crypto';

import { ThemeProvider } from '@mui/material/styles';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { useState } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { limitedQuestions } from './questionFixture';
import { normalization, subjectId, recurringSavedFixture, reportFixture, reportRequest } from './recurringMentionsFixture';
import { createRecurringMentionsClient, exportRecurringReport, parseRecurringReport, resolveRecurringQuote, type RecurringMentionsClient, type RecurringReportRequest } from '../src/analytics/recurringMentions';
import { parseSavedPreview } from '../src/analytics/textAnalysisContract';
import { RecurringMentionsReport } from '../src/components/analytics/RecurringMentionsReport';
import { findingsAccount, findingsBaselineFixture, findingsSource } from '../src/story-only/findingsFixtures';
import { acceptReadiness, startReadiness } from '../src/services/startupReadiness';
import { analyticsStore } from '../src/store/analyticsStore';
import { theme } from '../src/theme';
import { announcements, longGap } from './renewal';

const signal = () => new AbortController().signal;
function fixture() {
  return {
    capability: vi.fn<RecurringMentionsClient['capability']>(),
    report: vi.fn<RecurringMentionsClient['report']>(async (request) => parseRecurringReport(reportFixture(request), request)),
    evidence: vi.fn<RecurringMentionsClient['evidence']>(async (ref) => findingsSource(ref)),
  } satisfies RecurringMentionsClient;
}
beforeEach(() => vi.stubGlobal('crypto', webcrypto));
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe('Recurring mentions', () => {
  it.each([
    ['report_publication_changed', 503, true],
    ['report_expired', 503, false],
    ['report_publication_changed', 404, false],
  ] as const)('refreshes only a stale publication (%s, %i)', async (code, status, shouldRefresh) => {
    const updated = { ...findingsBaselineFixture, publication_id: '1123456789ab4def8123456789abcdef', publication_revision: 3 };
    const fetcher = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(Response.json({ detail: { code } }, { status }))
      .mockResolvedValueOnce(Response.json(reportFixture({ ...reportRequest, baseline: updated })));
    const client = createRecurringMentionsClient(fetcher);
    function Report() {
      const [baseline, setBaseline] = useState(findingsBaselineFixture);
      return <RecurringMentionsReport account={findingsAccount} baseline={baseline} client={client}
        onRefreshBaseline={() => { if (fetcher.mock.calls.length) setBaseline(updated); }} />;
    }
    render(<ThemeProvider theme={theme}><Report /></ThemeProvider>);
    fireEvent.click(screen.getByRole('button', { name: 'Open saved report' }));
    if (shouldRefresh) await screen.findByText('2 fans · 2 messages');
    else await screen.findByText(/couldn’t open the saved report/);
    const pins = fetcher.mock.calls.map(([url]) => new URL(String(url), location.origin).searchParams.get('expected_publication_id'));
    expect(pins).toEqual(shouldRefresh ? [findingsBaselineFixture.publication_id, updated.publication_id] : [findingsBaselineFixture.publication_id]);
  });
  it('stops after one automatic refresh if the publication changes again', async () => {
    const fetcher = vi.fn<typeof fetch>(async () => Response.json({ detail: { code: 'report_publication_changed' } }, { status: 503 }));
    const client = createRecurringMentionsClient(fetcher);
    const refresh = vi.fn();
    render(<ThemeProvider theme={theme}><RecurringMentionsReport account={findingsAccount} baseline={findingsBaselineFixture}
      client={client} onRefreshBaseline={refresh} /></ThemeProvider>);
    fireEvent.click(screen.getByRole('button', { name: 'Open saved report' }));
    await screen.findByText(/couldn’t open the saved report/);
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(refresh).toHaveBeenCalledTimes(2);
  });
  it('verifies the two distinct senders in the actual saved preview shape and keeps generic previews separate', async () => {
    const value = recurringSavedFixture(), id = value.output.contribution_id;
    await expect(parseSavedPreview(value, id)).resolves.toMatchObject({ schema_version: 'text-analysis-preview-saved.v2' });
    const revised = structuredClone(value);
    const policy = { policy_id: 'text-analysis-recurring-mentions-preview-selection.v1', revision: '1',
      sha256: 'b4b7db4c4ff91fa0971b5d5a2f0b1bf523b657a09b197952ab7987a684580630' };
    revised.disclosure.selection_policy = revised.output.selection_policy = policy;
    await expect(parseSavedPreview(revised, id)).resolves.toMatchObject({ disclosure: { selection_policy: policy } });
    revised.disclosure.selection_policy = revised.output.selection_policy = { ...policy, sha256: '0'.repeat(64) };
    await expect(parseSavedPreview(revised, id)).rejects.toThrow();
    const duplicate = structuredClone(value);
    for (const entry of duplicate.output.summaries[0].evidence) entry.source.speaker_ref = duplicate.output.summaries[0].evidence[0].source.speaker_ref;
    await expect(parseSavedPreview(duplicate, id)).rejects.toThrow();
    await expect(parseSavedPreview({ ...value, scope: { ...value.scope, message_cap: 32 } }, id)).rejects.toThrow();
    await expect(parseSavedPreview({ ...value, disclosure: { ...value.disclosure, selection_policy: { ...value.disclosure.selection_policy, revision: '1' } } }, id)).rejects.toThrow();
  });
  it('checks published totals, tied Unicode spellings, source versions and the exact lower date bound', () => {
    const value = reportFixture();
    expect(parseRecurringReport(value, reportRequest).row_page.total).toBe(1);
    const next = structuredClone(value);
    next.row_page.total = 2;
    next.row_page.items[0].literal_key = '\ue100';
    next.row_page.items.push({ ...next.row_page.items[0], subject_id: 2, literal_key: '🐟' });
    next.evidence_page.items.forEach((item) => { item.literal_key = '\ue100'; });
    expect(parseRecurringReport(next, reportRequest).row_page.total).toBe(2);
    next.row_page.items.reverse();
    expect(() => parseRecurringReport(next, reportRequest)).toThrow();
    const ref = value.evidence_page.items[0].reference;
    ref.sent_at = value.requested_window.start!;
    expect(() => parseRecurringReport(value, reportRequest)).toThrow();
    ref.sent_at = ref.sent_at.replace(/(?:\.\d+)?Z$/, '.000001Z');
    expect(() => parseRecurringReport(value, reportRequest)).toThrow();
    value.effective_window.start = ref.sent_at;
    expect(parseRecurringReport(value, reportRequest).evidence_page.total).toBe(2);
    ref.source_revision += 1;
    expect(() => parseRecurringReport(value, reportRequest)).toThrow();
  });
  it('checks each case variant against the spelling in its own quote', async () => {
    const client = fixture();
    const report = reportFixture();
    const row = report.row_page.items[0];
    row.literal_key = 'item';
    const item = report.evidence_page.items[0];
    for (const exact of ['ITEM', 'Item', 'item']) {
      item.literal_key = exact;
      const source = findingsSource(item.reference).items[0];
      client.evidence.mockResolvedValue(findingsSource(item.reference, { text: source.text.replace('item', exact) }));
      await expect(resolveRecurringQuote(client, report, row, item.reference, signal())).resolves.toBeDefined();
      const wrongCase = exact === 'item' ? 'ITEM' : 'item';
      client.evidence.mockResolvedValue(findingsSource(item.reference, { text: source.text.replace('item', wrongCase) }));
      await expect(resolveRecurringQuote(client, report, row, item.reference, signal())).rejects.toThrow();
    }
  });
  it('exports every page against the same normalization, even with no remaining phrases to page', async () => {
    const client = fixture();
    client.report.mockImplementation(async (request) => {
      const page = reportFixture(request);
      const total = 101, all = Array.from({ length: total }, (_, i) => {
        const reference = { ...reportFixture().evidence_page.items[0].reference, message_ref: `m1:${i.toString(16).padStart(64, '0')}` };
        return { subject_id: subjectId, literal_key: 'item', assessment: 'complete' as const, reference };
      });
      page.row_page.items = page.row_page.items.map((item) => ({ ...item, supporting_messages: total, occurrences: total }));
      const offset = Number(request.evidenceCursor ?? 0), end = offset + request.limit;
      page.evidence_page = { ...page.evidence_page, total, has_more: end < total,
        next_cursor: end < total ? String(end) : null, items: all.slice(offset, end) };
      return page;
    });
    const result = await exportRecurringReport(client, reportRequest.baseline, reportFixture(), signal());
    expect(result.phrases).toHaveLength(1);
    expect(result.sources).toHaveLength(101);
    expect(client.report.mock.calls.map(([r]) => [r.normalization, r.rowCursor, r.evidenceCursor])).toEqual([[normalization, null, null], [normalization, null, '100']]);
  });
  it('restores a first-page subject by its folded key when its ID and displayed capitalization change', async () => {
    const client = fixture(), selection = { current: 'item' as string | null };
    client.report.mockImplementation(async (request) => {
      const page = reportFixture({ ...request, subjectId: null });
      page.subject_id = request.subjectId;
      page.row_page.items[0] = { ...page.row_page.items[0], subject_id: 501, literal_key: 'ITEM' };
      for (const entry of page.evidence_page.items) entry.subject_id = 501;
      return parseRecurringReport(page, request);
    });
    render(<ThemeProvider theme={theme}><RecurringMentionsReport account={findingsAccount} baseline={findingsBaselineFixture}
      selection={selection} client={client} onRefreshBaseline={vi.fn()} /></ThemeProvider>);
    fireEvent.click(screen.getByRole('button', { name: 'Open saved report' }));
    expect(await screen.findByRole('region', { name: 'Quotes for ITEM' })).toBeTruthy();
    expect(client.report.mock.calls.map(([request]) => request.subjectId)).toEqual([null, 501]);
  });
  it('clears a remembered phrase outside the first page even when its old ID was reused', async () => {
    const client = fixture(), selection = { current: 'item' as string | null }, refresh = vi.fn();
    client.report.mockImplementation(async (request) => {
      const result = reportFixture(request), old = reportFixture().row_page.items[0];
      const rows = Array.from({ length: 20 }, (_, index) => ({ ...old, literal_key: 'a' + String(index).padStart(2, '0'),
        subject_id: index + 1 })).concat(old);
      const offset = Number(request.rowCursor ?? 0), end = offset + request.limit;
      result.row_page = { cursor: request.rowCursor, next_cursor: end < rows.length ? String(end) : null,
        limit: request.limit, total: rows.length, has_more: end < rows.length, items: rows.slice(offset, end) };
      return parseRecurringReport(result, request);
    });
    render(<ThemeProvider theme={theme}><RecurringMentionsReport account={findingsAccount} baseline={findingsBaselineFixture}
      selection={selection} client={client} onRefreshBaseline={refresh} /></ThemeProvider>);
    fireEvent.click(screen.getByRole('button', { name: 'Open saved report' }));
    await screen.findByRole('heading', { name: 'a00' });
    expect(client.report).toHaveBeenCalledTimes(1);
    expect(selection.current).toBeNull();
    expect(screen.queryByRole('region', { name: /^Quotes for/ })).toBeNull();
  });
  it('closes the optional entry on an absent capability and sends only same-origin passive requests', async () => {
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(new Response(null, { status: 404 }));
    const api = createRecurringMentionsClient(fetcher);
    expect(await api.capability(signal())).toBeNull();
    expect(fetcher).toHaveBeenCalledExactlyOnceWith('/api/v1/nlp/paid-insights', expect.objectContaining({
      method: 'GET', credentials: 'same-origin', redirect: 'error', cache: 'no-store',
    }));
  });
  it('opens a saved finding and its verified quote, preserves a selection on refresh, and suppresses a changed source', async () => {
    const client = fixture(), refresh = vi.fn();
    const view = render(<ThemeProvider theme={theme}><RecurringMentionsReport account={findingsAccount} baseline={findingsBaselineFixture}
      client={client} onRefreshBaseline={refresh} /></ThemeProvider>);
    expect(client.report).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Open saved report' }));
    await screen.findByText('2 fans · 2 messages');
    const toggle = screen.getByRole('button', { name: 'Show quotes for item' });
    toggle.focus();
    fireEvent.click(toggle);
    expect(document.activeElement).toBe(toggle);
    const hide = await screen.findByRole('button', { name: 'Hide quotes for item' });
    expect(hide).toBe(toggle);
    fireEvent.click(hide);
    expect(document.activeElement).toBe(toggle);
    expect(await screen.findByRole('button', { name: 'Show quotes for item' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: /^Open quote 1/ })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Show quotes for item' }));
    fireEvent.click(await screen.findByRole('button', { name: /^Open quote 1/ }));
    expect((await screen.findByRole('article', { name: 'Inbound message' })).querySelector('mark')?.textContent).toBe('item');
    fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(screen.queryByRole('button', { name: 'Check for report updates' })).toBeNull();
    const updated = { ...findingsBaselineFixture, publication_id: '1123456789ab4def8123456789abcdef', publication_revision: 3 };
    const prior = screen.getByText('2 fans · 2 messages');
    view.rerender(<ThemeProvider theme={theme}><RecurringMentionsReport account={findingsAccount} baseline={updated}
      client={client} onRefreshBaseline={refresh} /></ThemeProvider>);
    expect(prior.isConnected).toBe(true);
    await waitFor(() => expect(client.report.mock.calls.at(-1)?.[0]).toMatchObject({ baseline: updated, subjectId, normalization }));
    await screen.findByRole('button', { name: /^Open quote 1/ });
    client.evidence.mockImplementation(async (ref) => findingsSource(ref, { direction: 'outbound' }));
    fireEvent.click(screen.getByRole('button', { name: /^Open quote 2/ }));
    await screen.findByText(/couldn’t open this message/);
    expect(screen.queryByRole('article', { name: 'Inbound message' })).toBeNull();
    expect(refresh).toHaveBeenCalledTimes(1);
  });
  it('exports a free saved report through the desktop save picker with its grouped counts and exact spans', async () => {
    const client = fixture(), bytes: Uint8Array[] = [], close = vi.fn();
    const destination = new WritableStream({ write: (part) => { bytes.push(part); }, close });
    const picker = vi.fn(async () => ({ createWritable: async () => destination }));
    vi.stubGlobal('showSaveFilePicker', picker);
    render(<ThemeProvider theme={theme}><RecurringMentionsReport account={findingsAccount} baseline={findingsBaselineFixture}
      client={client} onRefreshBaseline={() => {}} /></ThemeProvider>);
    fireEvent.click(screen.getByRole('button', { name: 'Open saved report' }));
    const button = await screen.findByRole('button', { name: 'Export saved report' });
    fireEvent.click(button);
    await waitFor(() => expect(close).toHaveBeenCalledOnce());
    expect(picker).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ suggestedName: 'recurring-mentions.json' }));
    expect(picker.mock.invocationCallOrder[0]).toBeLessThan(client.report.mock.invocationCallOrder[1]);
    const exported = JSON.parse(bytes.map((part) => new TextDecoder().decode(part)).join(''));
    expect(exported.phrases).toEqual(reportFixture().row_page.items);
    expect(exported.sources).toEqual(reportFixture().evidence_page.items);
  });
  it('drops a late result after an account change', async () => {
    const client = fixture(), refresh = vi.fn();
    let done!: (report: ReturnType<typeof reportFixture>) => void;
    client.report.mockImplementationOnce((_r: RecurringReportRequest) => new Promise((resolve) => { done = resolve; }));
    const view = (account: string) => <ThemeProvider theme={theme}><RecurringMentionsReport key={account} account={account}
      baseline={findingsBaselineFixture} client={client} onRefreshBaseline={refresh} /></ThemeProvider>;
    const rendered = render(view(findingsAccount));
    fireEvent.click(screen.getByRole('button', { name: 'Open saved report' }));
    await waitFor(() => expect(client.report).toHaveBeenCalledOnce());
    rendered.rerender(view('another-test-account'));
    expect(client.report.mock.calls[0][1].aborted).toBe(true);
    done(reportFixture());
    expect(screen.queryByText('2 fans · 2 messages')).toBeNull();
  });
});

it('opens a long phrase without overflowing and keeps timeout feedback in the quote dialog', async () => {
  const client = fixture();
  const label = 'phrase'.repeat(36);
  client.report.mockImplementation(async request => {
    const report = reportFixture(request);
    report.row_page.items[0].literal_key = label;
    report.evidence_page.items.forEach(item => { item.literal_key = label; });
    return report;
  });
  client.evidence.mockImplementation(limitedQuestions.evidence);
  render(<ThemeProvider theme={theme}><RecurringMentionsReport account={findingsAccount} baseline={findingsBaselineFixture}
    client={client} onRefreshBaseline={vi.fn()} /></ThemeProvider>);
  fireEvent.click(screen.getByRole('button', { name: 'Open saved report' }));
  fireEvent.click(await screen.findByRole('button', { name: /Show quotes for/ }));
  const title = await screen.findByRole('heading', { name: /^Quotes for/ });
  expect(getComputedStyle(title).overflowWrap).toBe('anywhere');
  fireEvent.click(screen.getByRole('button', { name: /^Open quote 1/ }));
  expect(await screen.findByText('Opening this message took too long.')).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
  expect(await screen.findByText('This message can’t be opened right now.')).toBeTruthy();
});

it('offers a local retry only after the saved report lookup is unavailable', async () => {
  const refresh = vi.fn();
  const previous = analyticsStore.getState().publicationStatus;
  analyticsStore.setState({ publicationStatus: 'pending' });
  try {
    render(<ThemeProvider theme={theme}><RecurringMentionsReport account={findingsAccount} baseline={null}
      client={fixture()} onRefreshBaseline={refresh} /></ThemeProvider>);
    fireEvent.click(screen.getByRole('button', { name: 'Open saved report' }));
    expect(screen.queryByRole('button', { name: /Try again|Check for report updates/ })).toBeNull();
    act(() => analyticsStore.setState({ publicationStatus: 'unavailable' }));
    const status = screen.getByRole('status');
    expect(status.textContent).toBe('The saved report is unavailable right now.');
    expect(status.compareDocumentPosition(screen.getByRole('button', { name: 'Try again' })) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(refresh).toHaveBeenCalledTimes(2);
  } finally {
    act(() => analyticsStore.setState({ publicationStatus: previous }));
  }
});

it.each([false, true])('keeps the saved report dialog and selection while replacing its values, after a removal that is over: %s', async over => {
  vi.stubGlobal('fetch', vi.fn(() => new Promise(() => {})));
  const stop = startReadiness(vi.fn(), 'scope');
  const publish = (findings: 'ready' | 'starting', removals = 0) =>
    acceptReadiness({ binding: 'scope', inbox: 'ready', findings, analytics: 'starting', removals });
  publish('ready');
  try {
    const client = fixture();
    render(<ThemeProvider theme={theme}><RecurringMentionsReport account={findingsAccount} baseline={findingsBaselineFixture}
      client={client} onRefreshBaseline={vi.fn()} /></ThemeProvider>);
    fireEvent.click(screen.getByRole('button', { name: 'Open saved report' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Show quotes for item' }));
    fireEvent.click(await screen.findByRole('button', { name: /^Open quote 1/ }));
    await screen.findByRole('article', { name: 'Inbound message' });
    const close = screen.getByRole('button', { name: 'Close' });
    close.focus();
    act(() => { publish(over ? 'ready' : 'starting', Number(over)); });
    expect(screen.queryByRole('article', { name: 'Inbound message' })).toBeNull();
    expect(document.body.textContent).not.toContain('2 fans');
    expect(screen.queryByText(/Getting your report/)).toBeNull();
    expect(document.activeElement).toBe(close);
    expect(screen.getByRole('dialog')).toBeTruthy();
    act(() => { publish('ready', Number(over)); });
    await screen.findByRole('article', { name: 'Inbound message' });
    expect(document.activeElement).toBe(close);
    expect(client.evidence).toHaveBeenCalledTimes(2);
    expect(client.report.mock.calls.at(-1)?.[0].subjectId).toBe(subjectId);
  } finally { cleanup(); stop(); }
});

it.each([['report', 'Finding phrases…'], ['quote', 'Opening message…']])('says once in the saved %s what is coming while it is renewed', async (place, words) => {
  vi.stubGlobal('fetch', vi.fn(() => new Promise(() => {})));
  const stop = startReadiness(vi.fn(), 'scope');
  const publish = (findings: 'ready' | 'starting') => acceptReadiness({ binding: 'scope', inbox: 'ready', findings, analytics: 'starting' });
  publish('ready');
  const heard = announcements();
  try {
    render(<ThemeProvider theme={theme}><RecurringMentionsReport account={findingsAccount} baseline={findingsBaselineFixture}
      client={fixture()} onRefreshBaseline={vi.fn()} /></ThemeProvider>);
    fireEvent.click(screen.getByRole('button', { name: 'Open saved report' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Show quotes for item' }));
    const quote = await screen.findByRole('button', { name: /^Open quote 1/ });
    if (place === 'quote') {
      fireEvent.click(quote);
      await screen.findByRole('article', { name: 'Inbound message' });
    }
    heard.said.length = 0;
    vi.useFakeTimers();
    act(() => { publish('starting'); });
    await longGap(words, heard.said);
  } finally { vi.useRealTimers(); heard.stop(); cleanup(); stop(); }
});

it.each(['renewal', 'publication'])('uses new cursors to return to the same phrases and quotes after a %s', async mode => {
  vi.stubGlobal('fetch', vi.fn(() => new Promise(() => {})));
  const stop = startReadiness(vi.fn(), 'scope');
  const publish = (findings: 'ready' | 'starting') => acceptReadiness({ binding: 'scope', inbox: 'ready', findings, analytics: 'starting' });
  publish('ready');
  try {
    let token = 'first';
    const client = fixture();
    client.report.mockImplementation(async request => {
      const result = reportFixture({ ...request, rowCursor: null, evidenceCursor: null });
      result.row_page.total = 21;
      result.row_page.has_more = !request.rowCursor;
      result.row_page.next_cursor = request.rowCursor ? null : token + '-rows';
      if (!request.rowCursor) result.row_page.items = [];
      result.evidence_page.total = 21;
      result.evidence_page.has_more = !request.evidenceCursor;
      result.evidence_page.next_cursor = request.evidenceCursor ? null : token + '-quotes';
      return result;
    });
    const renderReport = (baseline = findingsBaselineFixture) => <ThemeProvider theme={theme}>
      <RecurringMentionsReport account={findingsAccount} baseline={baseline} client={client} onRefreshBaseline={vi.fn()} />
    </ThemeProvider>;
    const view = render(renderReport());
    const click = async (name: string) => fireEvent.click(await screen.findByRole('button', { name }));
    await click('Open saved report');
    await click('Next phrases');
    await click('Show quotes for item');
    await click('Next quotes');
    const quote = await screen.findByRole('button', { name: /^Open quote 21/ });
    client.report.mockClear();
    token = 'second';
    if (mode === 'renewal') act(() => { publish('starting'); publish('ready'); });
    else {
      view.rerender(renderReport({ ...findingsBaselineFixture, publication_id: '1123456789ab4def8123456789abcdef', publication_revision: 3 }));
      expect(quote.isConnected).toBe(true);
    }
    await waitFor(() => expect(client.report).toHaveBeenCalledTimes(4));
    await screen.findByRole('button', { name: /^Open quote 21/ });
    expect(client.report.mock.calls.map(([r]) => [r.rowCursor, r.evidenceCursor])).toEqual([
      [null, null], ['second-rows', null], ['second-rows', null], ['second-rows', 'second-quotes'],
    ]);
  } finally { cleanup(); stop(); }
});

it.each(['before', 'during'])('keeps a saved quote requested %s a publication', async when => {
  const client = fixture();
  const renderPage = (baseline = findingsBaselineFixture) => <ThemeProvider theme={theme}>
    <RecurringMentionsReport account={findingsAccount} baseline={baseline} client={client} onRefreshBaseline={vi.fn()} />
  </ThemeProvider>;
  const page = render(renderPage());
  fireEvent.click(screen.getByRole('button', { name: 'Open saved report' }));
  fireEvent.click(await screen.findByRole('button', { name: 'Show quotes for item' }));
  const button = await screen.findByRole('button', { name: /^Open quote 1/ });
  if (when === 'before') {
    fireEvent.click(button);
    await screen.findByRole('article', { name: 'Inbound message' });
  }
  const next = { ...findingsBaselineFixture, publication_id: '1123456789ab4def8123456789abcdef', publication_revision: 3 };
  const gate = Promise.withResolvers<void>();
  client.report.mockImplementationOnce(async request => { await gate.promise; return parseRecurringReport(reportFixture(request), request); });
  vi.useFakeTimers();
  try {
    page.rerender(renderPage(next));
    if (when === 'during') fireEvent.click(button);
    else expect(screen.getByRole('article', { name: 'Inbound message' })).toBeTruthy();
    await act(async () => vi.advanceTimersByTimeAsync(10));
    expect(client.evidence).toHaveBeenCalledTimes(when === 'during' ? 0 : 1);
    gate.resolve();
  } finally { vi.useRealTimers(); }
  await waitFor(() => expect(client.evidence.mock.calls.at(-1)?.[0]).toMatchObject({ report_publication: next.publication_id }));
  expect(await screen.findByRole('article', { name: 'Inbound message' })).toBeTruthy();
});
