import { webcrypto } from 'node:crypto';

import { ThemeProvider } from '@mui/material/styles';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { useState } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { limitedQuestions } from './questionFixture';
import { asPhrase, exportFixture, normalization, subjectId, recurringSavedFixture, reportFixture, reportRequest } from './recurringMentionsFixture';
import { FindingsClientError } from '../src/analytics/findingsClient';
import { FindingsContractError } from '../src/analytics/findingsContract';
import { createRecurringMentionsClient, exportRecurringReport, parseRecurringReport, resolveRecurringQuote, type RecurringMentionsClient, type RecurringReportRequest } from '../src/analytics/recurringMentions';
import { parseSavedPreview } from '../src/analytics/textAnalysisContract';
import { RecurringMentionsReport } from '../src/components/analytics/RecurringMentionsReport';
import { findingsAccount, findingsBaselineFixture, findingsSource } from '../src/story-only/findingsFixtures';
import { acceptReadiness, startReadiness } from '../src/services/startupReadiness';
import { analyticsStore } from '../src/store/analyticsStore';
import { theme } from '../src/theme';
import { PageHeader, pageStatus } from './pageHeader';
import { announcements, longGap, pass } from './renewal';

const signal = () => new AbortController().signal;
function fixture() {
  return {
    exportPage: vi.fn<RecurringMentionsClient['exportPage']>(async request => exportFixture(request)),
    capability: vi.fn<RecurringMentionsClient['capability']>(),
    report: vi.fn<RecurringMentionsClient['report']>(async (request) => parseRecurringReport(reportFixture(request), request)),
    evidence: vi.fn<RecurringMentionsClient['evidence']>(async (ref) => findingsSource(ref)),
  } satisfies RecurringMentionsClient;
}
beforeEach(() => vi.stubGlobal('crypto', webcrypto));
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });
const nextBaseline = { ...findingsBaselineFixture, publication_id: '1123456789ab4def8123456789abcdef', publication_revision: 3 };
/** Stops the clock of the page. The digests run on, so what follows them is waited for with `until`. */
const stopClock = () => vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date', 'performance'] });
async function until(check: () => void) {
  for (const end = performance.now() + 5000; ;) {
    await act(() => new Promise<void>(resolve => { setImmediate(resolve); }));
    try { check(); return; } catch (error) { if (performance.now() > end) throw error; }
  }
}

describe('Recurring mentions', () => {
  it.each([
    [503, true],
    [404, false],
  ] as const)('refreshes a stale publication and leaves a refusal (%i)', async (status, shouldRefresh) => {
    const fetcher = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(Response.json({ detail: { code: 'report_publication_changed' } }, { status }))
      .mockResolvedValueOnce(Response.json(reportFixture({ ...reportRequest, baseline: nextBaseline })));
    const client = createRecurringMentionsClient(fetcher);
    function Report() {
      const [baseline, setBaseline] = useState(findingsBaselineFixture);
      return <RecurringMentionsReport account={findingsAccount} baseline={baseline} client={client}
        onRefreshBaseline={() => { if (fetcher.mock.calls.length) setBaseline(nextBaseline); }} />;
    }
    render(<ThemeProvider theme={theme}><Report /></ThemeProvider>);
    if (shouldRefresh) await screen.findByText('2 fans · 2 messages');
    else expect(await screen.findByText('Your report isn’t available for this account.')).toBeTruthy();
    const pins = fetcher.mock.calls.map(([url]) => new URL(String(url), location.origin).searchParams.get('expected_publication_id'));
    expect(pins).toEqual(shouldRefresh ? [findingsBaselineFixture.publication_id, nextBaseline.publication_id] : [findingsBaselineFixture.publication_id]);
  });
  it('asks for the new publication once at once, and after that only with its repeats', async () => {
    const fetcher = vi.fn<typeof fetch>(async () => Response.json({ detail: { code: 'report_publication_changed' } }, { status: 503 }));
    const client = createRecurringMentionsClient(fetcher);
    const refresh = vi.fn();
    const asked = () => [fetcher.mock.calls.length, refresh.mock.calls.length];
    stopClock();
    try {
      render(<ThemeProvider theme={theme}><RecurringMentionsReport account={findingsAccount} baseline={findingsBaselineFixture}
        client={client} onRefreshBaseline={refresh} /></ThemeProvider>);
      await until(() => expect(asked()).toEqual([2, 1]));
      await pass(1900);
      expect(asked()).toEqual([2, 1]);
      await pass(100);
      await until(() => expect(asked()).toEqual([3, 2]));
    } finally { vi.useRealTimers(); }
  });
  it('repeats a failed read of the report by itself and says so only when it lasts', async () => {
    let status = 503;
    const fetcher = vi.fn<typeof fetch>(async () => status === 200 ? Response.json(reportFixture())
      : Response.json({ detail: { code: 'report_expired' } }, { status }));
    const client = createRecurringMentionsClient(fetcher);
    const refresh = vi.fn();
    const attempts = (count: number) => until(() => expect(fetcher).toHaveBeenCalledTimes(count));
    stopClock();
    try {
      render(<ThemeProvider theme={theme}><RecurringMentionsReport account={findingsAccount} baseline={findingsBaselineFixture}
        client={client} onRefreshBaseline={refresh} /></ThemeProvider>);
      await attempts(1);
      await pass(2000);
      await attempts(2);
      await pass(4000);
      await attempts(3);
      expect(screen.getByRole('button', { name: 'Your report couldn’t load. Show details' })).toBeTruthy();
      await pass(6000);
      status = 200;
      await pass(2000);
      await until(() => expect(screen.getByText('2 fans · 2 messages')).toBeTruthy());
      expect(screen.queryByRole('alert')).toBeNull();
      expect(fetcher).toHaveBeenCalledTimes(4);
      expect(new Set(fetcher.mock.calls.map(([url]) => String(url))).size).toBe(1);
      expect(refresh).not.toHaveBeenCalled();
    } finally { vi.useRealTimers(); }
  });
  it.each(['repeats', 'none'] as const)('keeps the phrases of the last report unless the account doesn’t have it (%s)', async recovery => {
    const client = fixture();
    const show = (baseline = findingsBaselineFixture) => <ThemeProvider theme={theme}><PageHeader />
      <RecurringMentionsReport account={findingsAccount} baseline={baseline} client={client} onRefreshBaseline={vi.fn()} /></ThemeProvider>;
    const page = render(show());
    const phrases = await screen.findByText('2 fans · 2 messages');
    const before = pageStatus();
    const read = client.report.getMockImplementation()!;
    client.report.mockClear().mockRejectedValue(new FindingsClientError('error', 'failed', recovery));
    stopClock();
    try {
      page.rerender(show(nextBaseline));
      await until(() => expect(client.report).toHaveBeenCalledTimes(1));
      if (recovery === 'none') {
        await until(() => expect(screen.getByText('Your report isn’t available for this account.')).toBeTruthy());
        expect(phrases.isConnected).toBe(false);
        await pass(60_000);
        expect(client.report).toHaveBeenCalledTimes(1);
        return;
      }
      await pass(2900);
      expect([phrases.isConnected, pageStatus()]).toEqual([true, before]);
      await pass(100);
      expect(screen.getByRole('button', { name: /Your report couldn’t update/ })).toBeTruthy();
      expect([phrases.isConnected, screen.queryByRole('alert')]).toEqual([true, null]);
      client.report.mockImplementation(read);
      await pass(30_000);
      await until(() => expect(pageStatus()).toEqual(before));
      expect(screen.getByText('2 fans · 2 messages')).toBeTruthy();
      expect(client.report.mock.lastCall![0].baseline).toEqual(nextBaseline);
    } finally { vi.useRealTimers(); }
  });
  it('starts at the first page again when the place in the list is refused', async () => {
    const client = fixture();
    client.report.mockImplementation(async request => {
      if (request.evidenceCursor) throw new FindingsClientError('error', '', 'invalid');
      const result = reportFixture({ ...request, rowCursor: null });
      Object.assign(result.evidence_page, { total: 21, has_more: true, next_cursor: 'quotes' });
      return result;
    });
    render(<ThemeProvider theme={theme}><PageHeader /><RecurringMentionsReport account={findingsAccount} baseline={findingsBaselineFixture}
      client={client} onRefreshBaseline={vi.fn()} /></ThemeProvider>);
    fireEvent.click(await screen.findByRole('button', { name: 'Next messages' }));
    await waitFor(() => expect(client.report.mock.calls.map(([r]) => r.evidenceCursor).slice(-2)).toEqual(['quotes', null]));
    await waitFor(() => expect((screen.getByRole('button', { name: 'Next messages' }) as HTMLButtonElement).disabled).toBe(false));
    expect(screen.getByRole('button', { name: /^Taylor/ })).toBeTruthy();
    expect(screen.queryByText(/couldn’t load/)).toBeNull();
  });
  it('doesn’t start again and again when every place in the list is refused', async () => {
    const client = fixture();
    client.report.mockImplementation(async request => {
      if (request.subjectId !== null) throw new FindingsClientError('error', '', 'invalid');
      const result = reportFixture(request);
      result.row_page.items.push({ ...structuredClone(result.row_page.items[0]), subject_id: 7, literal_key: 'other' });
      result.row_page.total = 2;
      return result;
    });
    render(<ThemeProvider theme={theme}><PageHeader /><RecurringMentionsReport account={findingsAccount} baseline={findingsBaselineFixture}
      client={client} onRefreshBaseline={vi.fn()} /></ThemeProvider>);
    fireEvent.click(await screen.findByRole('button', { name: /other.*fans/ }));
    await waitFor(() => expect(client.report.mock.calls.map(([r]) => r.subjectId)).toEqual([null, 7, null, 7]));
    expect(await screen.findByText(/couldn’t load/)).toBeTruthy();
    expect(client.report).toHaveBeenCalledTimes(4);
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
    const preview = next.row_page.items[0].preview;
    next.row_page.items = ['\ue100', '🐟'].map((literal_key, index) => ({ ...next.row_page.items[0], literal_key,
      subject_id: subjectId + index, preview: asPhrase(preview, literal_key, subjectId + index) }));
    next.evidence_page.items = next.evidence_page.items.map(item => asPhrase(item, '\ue100'));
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
    client.exportPage.mockImplementation(async (request) => {
      const page = exportFixture(request);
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
    expect(client.exportPage.mock.calls.map(([r]) => [r.normalization, r.rowCursor, r.evidenceCursor])).toEqual([[normalization, null, null], [normalization, null, '100']]);
  });
  it('restores a first-page subject by its folded key when its ID and displayed capitalization change', async () => {
    const client = fixture(), selection = { current: 'item' as string | null };
    client.report.mockImplementation(async (request) => {
      const page = reportFixture({ ...request, subjectId: null });
      page.subject_id = 501;
      page.row_page.items[0].preview.subject_id = 501;
      page.row_page.items[0] = { ...page.row_page.items[0], subject_id: 501, literal_key: 'ITEM' };
      for (const entry of page.evidence_page.items) entry.subject_id = 501;
      return parseRecurringReport(page, request);
    });
    render(<ThemeProvider theme={theme}><RecurringMentionsReport account={findingsAccount} baseline={findingsBaselineFixture}
      selection={selection} client={client} onRefreshBaseline={vi.fn()} /></ThemeProvider>);
    expect(await screen.findByRole('region', { name: 'ITEM' })).toBeTruthy();
    expect(client.report.mock.calls.map(([request]) => request.subjectId)).toEqual([null]);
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
      for (const row of result.row_page.items) row.preview = asPhrase(row.preview, row.literal_key, row.subject_id);
      result.subject_id = result.row_page.items[0].subject_id;
      result.evidence_page.items = result.evidence_page.items.map(item => asPhrase(item, result.row_page.items[0].literal_key, result.subject_id!));
      return parseRecurringReport(result, request);
    });
    render(<ThemeProvider theme={theme}><RecurringMentionsReport account={findingsAccount} baseline={findingsBaselineFixture}
      selection={selection} client={client} onRefreshBaseline={refresh} /></ThemeProvider>);
    await screen.findByRole('heading', { name: 'a00' });
    expect(client.report).toHaveBeenCalledTimes(1);
    expect(selection.current).toBe('a00');
    expect(screen.queryByRole('region', { name: 'item' })).toBeNull();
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
    await screen.findByText('2 fans · 2 messages');
    const button = screen.getByRole('button', { name: /^Taylor/ });
    expect(button.querySelector('mark')?.textContent).toBe('item');
    button.focus();
    fireEvent.click(await screen.findByRole('button', { name: /^Taylor/ }));
    expect((await screen.findByRole('article', { name: 'Inbound message' })).querySelector('mark')?.textContent).toBe('item');
    fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(screen.queryByRole('button', { name: 'Check for report updates' })).toBeNull();
    const updated = { ...findingsBaselineFixture, publication_id: '1123456789ab4def8123456789abcdef', publication_revision: 3 };
    const prior = screen.getByText('2 fans · 2 messages');
    view.rerender(<ThemeProvider theme={theme}><RecurringMentionsReport account={findingsAccount} baseline={updated}
      client={client} onRefreshBaseline={refresh} /></ThemeProvider>);
    expect(prior.isConnected).toBe(true);
    await waitFor(() => expect(client.report.mock.calls.at(-1)?.[0]).toMatchObject({ baseline: updated, subjectId: null }));
    await screen.findByRole('button', { name: /^Taylor/ });
    client.evidence.mockImplementation(async (ref) => findingsSource(ref, { direction: 'outbound' }));
    fireEvent.click(screen.getByRole('button', { name: /^Riley/ }));
    await screen.findByRole('button', { name: /This message couldn’t load/ }, { timeout: 5000 });
    expect(screen.queryByRole('article', { name: 'Inbound message' })).toBeNull();
    expect(refresh).not.toHaveBeenCalled();
  });
  it('exports a free saved report through the desktop save picker with its grouped counts and exact spans', async () => {
    const client = fixture(), bytes: Uint8Array[] = [], close = vi.fn();
    const destination = new WritableStream({ write: (part) => { bytes.push(part); }, close });
    const picker = vi.fn(async () => ({ createWritable: async () => destination }));
    vi.stubGlobal('showSaveFilePicker', picker);
    render(<ThemeProvider theme={theme}><RecurringMentionsReport account={findingsAccount} baseline={findingsBaselineFixture}
      client={client} onRefreshBaseline={() => {}} /></ThemeProvider>);
    const button = await screen.findByRole('button', { name: 'Export report' });
    fireEvent.click(button);
    await waitFor(() => expect(close).toHaveBeenCalledOnce());
    expect(picker).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ suggestedName: 'recurring-mentions.json' }));
    expect(picker.mock.invocationCallOrder[0]).toBeLessThan(client.exportPage.mock.invocationCallOrder[0]);
    const exported = JSON.parse(bytes.map((part) => new TextDecoder().decode(part)).join(''));
    expect(exported.phrases).toEqual(exportFixture().row_page.items);
    expect(exported.sources).toEqual(exportFixture().evidence_page.items);
  });
  it('drops a late result after an account change', async () => {
    const client = fixture(), refresh = vi.fn();
    let done!: (report: ReturnType<typeof reportFixture>) => void;
    client.report.mockImplementationOnce((_r: RecurringReportRequest) => new Promise((resolve) => { done = resolve; }));
    const view = (account: string) => <ThemeProvider theme={theme}><RecurringMentionsReport key={account} account={account}
      baseline={findingsBaselineFixture} client={client} onRefreshBaseline={refresh} /></ThemeProvider>;
    const rendered = render(view(findingsAccount));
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
  const title = await screen.findByRole('heading', { name: label });
  expect(getComputedStyle(title).overflowWrap).toBe('anywhere');
  vi.useFakeTimers();
  try {
    fireEvent.click(screen.getByRole('button', { name: /^Taylor/ }));
    await act(async () => vi.advanceTimersByTimeAsync(3100));
    expect(screen.getByRole('button', { name: /This message couldn’t load/ })).toBeTruthy();
    expect(title.isConnected).toBe(true);
  } finally { vi.useRealTimers(); }
});

it('marks the title when the lookup of a newer report fails, and keeps the shown one', async () => {
  const refresh = vi.fn();
  const { publicationStatus, publicationFailure } = analyticsStore.getState();
  try {
    render(<ThemeProvider theme={theme}><PageHeader /><RecurringMentionsReport account={findingsAccount} baseline={findingsBaselineFixture}
      client={fixture()} onRefreshBaseline={refresh} /></ThemeProvider>);
    const title = await screen.findByRole('heading', { level: 2 });
    act(() => analyticsStore.setState({ publicationStatus: 'available', publicationFailure: {
      recovery: 'repeats', since: Date.now(), next: null, answer: null } }));
    expect(screen.getByRole('button', { name: /Your report couldn’t update/ })).toBeTruthy();
    expect(title.isConnected).toBe(true);
  } finally {
    act(() => analyticsStore.setState({ publicationStatus, publicationFailure }));
  }
});

it('offers another try only where the lookup of the saved report can succeed with it', async () => {
  const refresh = vi.fn();
  const { publicationStatus, publicationFailure } = analyticsStore.getState();
  analyticsStore.setState({ publicationStatus: 'pending' });
  try {
    render(<ThemeProvider theme={theme}><RecurringMentionsReport account={findingsAccount} baseline={null}
      client={fixture()} onRefreshBaseline={refresh} /></ThemeProvider>);
    expect(screen.queryByRole('button', { name: /Try again|Check for report updates/ })).toBeNull();
    act(() => analyticsStore.setState({ publicationStatus: 'unavailable', publicationFailure: null }));
    expect(screen.getByText('Your report isn’t ready yet.')).toBeTruthy();
    expect(screen.queryByRole('button')).toBeNull();
    for (const recovery of ['repeats', 'none'] as const) {
      act(() => analyticsStore.setState({ publicationFailure: { recovery,
        since: Date.now(), next: null, answer: null } }));
      if (recovery === 'none') expect(screen.getByText('Your report isn’t available for this account.')).toBeTruthy();
      else expect(screen.getByRole('button', { name: /Your report couldn’t load/ })).toBeTruthy();
      expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
    }
    expect(refresh).not.toHaveBeenCalled();
  } finally {
    act(() => analyticsStore.setState({ publicationStatus, publicationFailure }));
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
    fireEvent.click(await screen.findByRole('button', { name: /^Taylor/ }));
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
    expect(client.report.mock.calls.at(-1)?.[0].subjectId).toBeNull();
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
    const quote = await screen.findByRole('button', { name: /^Taylor/ });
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
      if (!request.rowCursor) result.row_page.items[0].literal_key = 'first';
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
    await click('Next phrases');
    await screen.findByRole('heading', { name: 'item' });
    await click('Next messages');
    await waitFor(() => expect(client.report.mock.calls.at(-1)?.[0].evidenceCursor).toBe('first-quotes'));
    const quote = await screen.findByRole('button', { name: /^Taylor/ });
    client.report.mockClear();
    token = 'second';
    if (mode === 'renewal') act(() => { publish('starting'); publish('ready'); });
    else {
      view.rerender(renderReport({ ...findingsBaselineFixture, publication_id: '1123456789ab4def8123456789abcdef', publication_revision: 3 }));
      expect(quote.isConnected).toBe(true);
    }
    await waitFor(() => expect(client.report).toHaveBeenCalledTimes(4));
    await screen.findByRole('button', { name: /^Taylor/ });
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
  const button = await screen.findByRole('button', { name: /^Taylor/ });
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

it('checks the passage offset in Unicode characters and the marked phrase in browser units', () => {
  const page = reportFixture();
  const item = page.evidence_page.items[0];
  Object.assign(item, { passage_start: 600, text: '…😀 item!', browser_span: { start: 4, end: 8 } });
  item.reference.span = { start: 602, end: 606 };
  expect(parseRecurringReport(page, reportRequest).evidence_page.items[0]).toEqual(item);
  item.passage_start = 599;
  expect(() => parseRecurringReport(page, reportRequest)).toThrow();
  item.passage_start = 600;
  item.text = '…😀 test!';
  expect(() => parseRecurringReport(page, reportRequest)).toThrow();
});

it('expands one fan in place and opens the earlier message with its own reference', async () => {
  const client = fixture();
  const page = reportFixture();
  const latest = page.evidence_page.items[0];
  latest.additional_messages = 1;
  const row = page.row_page.items[0];
  row.supporting_messages = row.occurrences = 3;
  page.coverage = { ...page.coverage!, complete_messages: 3, uncertain_messages: 0 };
  const previous = structuredClone(page);
  const old = previous.evidence_page.items[0];
  old.additional_messages = 0;
  old.text = old.text.replace('and item', 'in the past');
  old.reference.message_ref = 'm1:' + 'c'.repeat(64);
  previous.speaker_ref = old.speaker_ref;
  previous.evidence_page = { ...previous.evidence_page, total: 1, items: [old] };
  client.report.mockImplementationOnce(async request => parseRecurringReport(previous, request));
  const refresh = vi.fn();
  const view = (value: typeof page) => <ThemeProvider theme={theme}>
    <RecurringMentionsReport account={findingsAccount} baseline={{ ...findingsBaselineFixture, ...value.publication }}
      client={client} onRefreshBaseline={refresh} initialPage={value} />
  </ThemeProvider>;
  const mounted = render(view(page));
  const expand = await screen.findByRole('button', { name: '1 more from this fan' });
  expect(client.report).not.toHaveBeenCalled();
  fireEvent.click(expand);
  const earlier = await screen.findByRole('button', { name: /in the past/ });
  expect(client.report).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ speakerRef: latest.speaker_ref, subjectId }), expect.any(AbortSignal));
  expect(earlier.querySelector('mark')?.textContent).toBe('item');
  earlier.focus();
  fireEvent.click(earlier);
  await screen.findByRole('article', { name: 'Inbound message' });
  expect(client.evidence).toHaveBeenCalledExactlyOnceWith(old.reference, expect.any(AbortSignal));
  const next = structuredClone(page);
  next.publication.publication_id = '1123456789ab4def8123456789abcdef';
  const renewed = structuredClone(previous);
  renewed.publication = next.publication;
  renewed.evidence_page.items[0].reference.report_publication = next.publication.publication_id;
  const gate = Promise.withResolvers<void>();
  client.report.mockImplementationOnce(async () => { await gate.promise; return renewed; });
  mounted.rerender(view(next));
  await waitFor(() => expect(client.report).toHaveBeenCalledTimes(2));
  expect(earlier.isConnected).toBe(false);
  expect(screen.getByRole('dialog')).toBeTruthy();
  expect(screen.queryByRole('article')).toBeNull();
  await act(async () => gate.resolve());
  await screen.findByRole('article', { name: 'Inbound message' });
  expect(client.evidence.mock.calls.at(-1)?.[0].report_publication).toBe(next.publication.publication_id);
  fireEvent.click(screen.getByRole('button', { name: 'Close' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  const refreshed = screen.getByRole('button', { name: /in the past/ });
  expect(document.activeElement).toBe(refreshed);
  fireEvent.click(screen.getByRole('button', { name: 'Show less' }));
  expect(refreshed.isConnected).toBe(false);
});

describe('The earlier messages of a fan that can’t be read', () => {
  const client = fixture();
  const page = reportFixture();
  page.evidence_page.items[0].additional_messages = 1;
  const row = page.row_page.items[0];
  row.supporting_messages = row.occurrences = 3;
  page.coverage = { ...page.coverage!, complete_messages: 3, uncertain_messages: 0 };
  const next = { ...structuredClone(page), publication: { ...page.publication, publication_id: nextBaseline.publication_id } };
  const earlier = async (request: RecurringReportRequest) => {
    const answer = structuredClone(page);
    const [old] = answer.evidence_page.items;
    old.additional_messages = 0;
    old.text = old.text.replace('and item', 'in the past');
    old.reference = { ...old.reference, message_ref: 'm1:' + 'c'.repeat(64), report_publication: request.baseline.publication_id };
    return { ...answer, publication: { ...page.publication, publication_id: request.baseline.publication_id }, speaker_ref: old.speaker_ref,
      evidence_page: { ...answer.evidence_page, total: 1, items: [old] } };
  };
  const view = (value: typeof page) => <ThemeProvider theme={theme}>
    <RecurringMentionsReport account={findingsAccount} baseline={{ ...findingsBaselineFixture, ...value.publication }}
      client={client} onRefreshBaseline={vi.fn()} initialPage={value} />
  </ThemeProvider>;
  const fan = () => screen.getAllByRole('button', { name: /^Taylor/ })[0].parentElement!;
  const usable = () => [screen.getByRole('button', { name: 'Export report' }), screen.getAllByRole('button', { name: /^Taylor/ })[0]]
    .map(button => !(button as HTMLButtonElement).disabled);
  beforeEach(() => { client.report.mockReset().mockImplementation(earlier); });
  afterEach(() => vi.useRealTimers());

  it.each([
    ['refused', () => Promise.reject(new FindingsClientError('unavailable', '')), 0, /Earlier messages are no longer available\.$/],
    ['unreadable', () => Promise.reject(new FindingsContractError()), 2900, null],
    ['failing', () => Promise.reject(new FindingsClientError('error', '')), 2900, null],
    ['without an answer', () => new Promise<never>(() => {}), 11_900, null],
  ])('leaves the new report usable: %s', async (_, answer, quietly, words) => {
    const mounted = render(view(page));
    fireEvent.click(await screen.findByRole('button', { name: '1 more from this fan' }));
    await screen.findByRole('button', { name: /in the past/ });
    client.report.mockReset().mockImplementation(answer);
    stopClock();
    mounted.rerender(view(next));
    await until(() => expect(client.report).toHaveBeenCalledOnce());
    if (quietly) {
      await pass(quietly);
      expect(fan().textContent).toMatch(/Loading…$/);
      await pass(2200);
    }
    if (words) await until(() => expect(fan().textContent).toMatch(words));
    else expect(screen.getByRole('button', { name: /Earlier messages couldn’t load/ })).toBeTruthy();
    expect(usable()).toEqual([true, true]);
    const reads = client.report.mock.calls.length;
    await pass(60_000);
    if (!quietly) expect(client.report).toHaveBeenCalledTimes(reads);
    client.report.mockImplementation(earlier);
    if (quietly) await pass(45_000);
    else return;
    await until(() => expect(fan().textContent).toMatch(/in the past.*Show less$/));
  });

  it('repeats the first read by itself, and a new report replaces it', async () => {
    client.report.mockRejectedValue(new FindingsClientError('error', ''));
    stopClock();
    const mounted = render(view(page));
    await until(() => expect(screen.getByRole('button', { name: '1 more from this fan' })).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: '1 more from this fan' }));
    await until(() => expect(client.report).toHaveBeenCalledOnce());
    await pass(2000);
    await until(() => expect(client.report).toHaveBeenCalledTimes(2));
    client.report.mockImplementation(earlier);
    mounted.rerender(view(next));
    await until(() => expect(fan().textContent).toMatch(/in the past.*Show less$/));
    expect(client.report.mock.lastCall![0].baseline.publication_id).toBe(nextBaseline.publication_id);
  });
});

it('withdraws the phrase, count, names and open card at expiry even during a replacement read', async () => {
  const client = fixture();
  const page = reportFixture();
  const deadline = Date.now() + 60_000;
  page.expires_at = new Date(deadline).toISOString();
  const refresh = vi.fn();
  const show = (baseline = findingsBaselineFixture) => <ThemeProvider theme={theme}>
    <RecurringMentionsReport account={findingsAccount} baseline={baseline} client={client} initialPage={page} onRefreshBaseline={refresh} />
  </ThemeProvider>;
  const view = render(show());
  fireEvent.click(await screen.findByRole('button', { name: /^Taylor/ }));
  await screen.findByRole('article', { name: 'Inbound message' });
  client.report.mockImplementation(() => new Promise(() => {}));
  view.rerender(show({ ...findingsBaselineFixture, publication_id: '1123456789ab4def8123456789abcdef', publication_revision: 3 }));
  await waitFor(() => expect(client.report).toHaveBeenCalledOnce());
  const clock = vi.spyOn(Date, 'now').mockReturnValue(deadline);
  try {
    fireEvent.focus(window);
    expect(client.report.mock.calls[0][1].aborted).toBe(true);
    expect(document.body.textContent).not.toMatch(/Taylor|Riley|item|2 fans/u);
    expect(refresh).toHaveBeenCalledOnce();
  } finally { clock.mockRestore(); }
});

it('keeps new phrases out of the list until requested and searches only the displayed page', async () => {
  const client = fixture();
  const first = reportFixture();
  const refresh = vi.fn();
  const show = (value: typeof first) => <ThemeProvider theme={theme}>
    <RecurringMentionsReport account={findingsAccount} baseline={{ ...findingsBaselineFixture, ...value.publication }}
      client={client} initialPage={value} onRefreshBaseline={refresh} />
  </ThemeProvider>;
  const view = render(show(first));
  const held = await screen.findByRole('button', { name: /item.*2 fans/ });
  held.focus();
  expect(screen.queryByRole('button', { name: 'Search phrases' })).toBeNull();
  const next = structuredClone(first);
  next.publication.publication_id = '1123456789ab4def8123456789abcdef';
  const row = next.row_page.items[0];
  const additions = Array.from({ length: 10 }, (_, index) => {
    const phrase = 'arrived ' + index;
    return { ...row, literal_key: phrase, subject_id: index + 1, preview: asPhrase(row.preview, phrase, index + 1) };
  });
  next.row_page.items = [...additions, row];
  next.row_page.total = next.row_page.items.length;
  view.rerender(show(next));
  const reveal = await screen.findByRole('button', { name: 'Show 10 new phrases' });
  expect(document.activeElement).toBe(held);
  expect(screen.queryByText('arrived 0')).toBeNull();
  fireEvent.click(reveal);
  expect(screen.getByText('arrived 0')).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'Search phrases' }));
  const search = screen.getByRole('textbox');
  expect(document.activeElement).toBe(search);
  fireEvent.change(search, { target: { value: 'ARRIVED 3' } });
  expect(screen.getByText('arrived 3')).toBeTruthy();
  expect(screen.queryByText('arrived 0')).toBeNull();
  expect(client.report).not.toHaveBeenCalled();
});

it('distinguishes a first read, an empty result and an empty account without offering an empty export', async () => {
  const page = reportFixture();
  page.subject_id = null;
  page.row_page = { ...page.row_page, items: [], total: 0 };
  page.evidence_page = { ...page.evidence_page, items: [], total: 0 };
  const client = fixture();
  const refresh = vi.fn();
  const show = (initialPage = page, complete = false) => <ThemeProvider theme={theme}>
    <RecurringMentionsReport account={findingsAccount} baseline={findingsBaselineFixture} client={client} initialPage={initialPage}
      onRefreshBaseline={refresh} progress={{ title: complete ? 'Your report is ready' : 'Reading each message', total: 3, processed: complete ? 3 : 2, complete }} />
  </ThemeProvider>;
  const view = render(show());
  expect(await screen.findByText('A phrase appears here when two or more fans use it.')).toBeTruthy();
  expect(screen.getByRole('progressbar', { name: 'Report progress' })).toBeTruthy();
  expect(screen.queryByRole('button', { name: 'Export report' })).toBeNull();
  view.rerender(show(page, true));
  expect(await screen.findByText('We didn’t find a phrase used by two or more fans.')).toBeTruthy();
  expect(screen.getByText('1 more couldn’t be read')).toBeTruthy();
  const empty = { ...page, coverage: { ...page.coverage!, eligible_messages: 0, complete_messages: 0, uncertain_messages: 0 } };
  view.rerender(show(empty, true));
  expect(await screen.findByText('No fan messages to check')).toBeTruthy();
  expect(screen.queryByText(/couldn’t be read/)).toBeNull();
  expect(screen.queryByRole('button', { name: 'Export report' })).toBeNull();
});

function fullPageUpdate() {
  const client = fixture();
  const first = reportFixture();
  const template = first.row_page.items[0];
  const phrase = (subject_id: number) => {
    const literal_key = 'phrase ' + String(subject_id).padStart(2, '0');
    return { ...template, subject_id, literal_key, preview: asPhrase(template.preview, literal_key, subject_id) };
  };
  first.row_page.items = Array.from({ length: 20 }, (_, i) => phrase(i + 2));
  first.row_page.total = 21;
  first.row_page.has_more = true;
  first.row_page.next_cursor = 'next';
  first.subject_id = 2;
  const next = structuredClone(first);
  next.publication.publication_id = '1123456789ab4def8123456789abcdef';
  next.row_page.items = [phrase(1), ...first.row_page.items.slice(0, -1)];
  next.subject_id = 1;
  client.report.mockImplementation(async request => ({
    ...(request.baseline.publication_id === next.publication.publication_id ? next : first), subject_id: request.subjectId,
  }));
  const refresh = vi.fn();
  const show = (value: typeof first) => <ThemeProvider theme={theme}>
    <RecurringMentionsReport account={findingsAccount} baseline={{ ...findingsBaselineFixture, ...value.publication }}
      client={client} initialPage={value} onRefreshBaseline={refresh} />
  </ThemeProvider>;
  const view = render(show(first));
  return { client, first, next, publish: () => view.rerender(show(next)) };
}

it('keeps the first 20 positions and a visible selection when an arrival displaces the selected last row during search', async () => {
  const { publish } = fullPageUpdate();
  const held = await screen.findByRole('button', { name: /phrase 02/ });
  fireEvent.click(screen.getByRole('button', { name: /phrase 21/ }));
  await screen.findByRole('heading', { name: 'phrase 21' });
  fireEvent.click(screen.getByRole('button', { name: 'Search phrases on this page' }));
  const search = screen.getByRole('textbox', { name: 'Search phrases on this page' });
  fireEvent.change(search, { target: { value: 'phrase' } });
  publish();
  const reveal = await screen.findByRole('button', { name: 'Show 1 new phrase' });
  await screen.findByRole('heading', { name: 'phrase 02' });
  expect(screen.getAllByRole('button', { name: /^phrase / })[0]).toBe(held);
  expect(held.parentElement?.lastElementChild).toBe(reveal);
  expect(screen.queryByText('phrase 01')).toBeNull();
  expect(screen.queryByText('phrase 21')).toBeNull();
  fireEvent.change(search, { target: { value: 'phrase 01' } });
  expect(screen.getByText('No matching phrases on this page.')).toBeTruthy();
  expect(screen.getByRole('button', { name: 'Next phrases' })).toHaveProperty('disabled', false);
  fireEvent.click(reveal);
  expect(screen.getByRole('button', { name: /phrase 01/ })).toBeTruthy();
});

describe('The messages of a phrase that can’t be read', () => {
  async function choose(error: Error) {
    const { client } = fullPageUpdate();
    await screen.findByRole('heading', { name: 'phrase 02' });
    const read = client.report.getMockImplementation()!;
    client.report.mockRejectedValue(error);
    stopClock();
    fireEvent.click(screen.getByRole('button', { name: /phrase 03/ }));
    await until(() => expect(client.report).toHaveBeenCalledOnce());
    const pressed = () => screen.getAllByRole('button', { pressed: true }).map(row => row.dataset.resultKey);
    return { client, pressed, answer: () => client.report.mockImplementation(read) };
  }
  const pane = () => screen.getByRole('region', { name: 'phrase 03' }).textContent;
  afterEach(() => vi.useRealTimers());

  it('leaves the phrases and the name of the chosen one, and repeats by itself', async () => {
    const { pressed, answer } = await choose(new FindingsClientError('error', 'failed'));
    await pass(2900);
    expect(pane()).toMatch(/^phrase 03\d+ fans · \d+ messages$/);
    await pass(100);
    expect(screen.getByRole('button', { name: 'Messages couldn’t load. Show details' })).toBeTruthy();
    expect(pressed()).toEqual(['phrase 03']);
    expect([screen.queryByRole('alert'), screen.queryByRole('button', { name: 'Try again' })]).toEqual([null, null]);
    answer();
    await pass(30_000);
    await until(() => expect(pane()).not.toMatch(/couldn’t load|Loading/));
    expect(pressed()).toEqual(['phrase 03']);
  });
  it('returns to the phrase before it', async () => {
    const { pressed, answer } = await choose(new FindingsClientError('unavailable', 'refused'));
    await until(() => expect(screen.getByText('These messages are no longer available.')).toBeTruthy());
    expect([pressed(), screen.queryByRole('alert'), screen.queryByRole('button', { name: 'Try again' })]).toEqual([['phrase 03'], null, null]);
    answer();
    fireEvent.click(screen.getByRole('button', { name: /phrase 02/ }));
    await until(() => expect(screen.getByRole('region', { name: 'phrase 02' }).textContent).not.toMatch(/Loading|available/));
    expect(pressed()).toEqual(['phrase 02']);
  });
  it('offers another try after an answer that can’t be read', async () => {
    const { client, pressed, answer } = await choose(new FindingsContractError());
    await pass(3100);
    expect(screen.getByRole('button', { name: 'Messages couldn’t load. Show details' })).toBeTruthy();
    expect(client.report.mock.calls.length).toBeGreaterThan(1);
    answer();
    await pass(30_000);
    await until(() => expect(pane()).not.toMatch(/couldn’t load|Loading/));
    expect(pressed()).toEqual(['phrase 03']);
  });
});

it('closes the old quote and resets message paging when the same message also contains the visible replacement phrase', async () => {
  const { client, first, next, publish } = fullPageUpdate();
  const text = 'phrase 21 and phrase 20';
  client.report.mockImplementation(async request => {
    const page = structuredClone(request.baseline.publication_id === next.publication.publication_id ? next : first);
    const id = request.subjectId!;
    const literal_key = 'phrase ' + id;
    const start = text.indexOf(literal_key);
    const span = { start, end: start + literal_key.length };
    page.subject_id = id;
    const item = page.evidence_page.items[0];
    page.evidence_page = { ...page.evidence_page, total: 21, has_more: !request.evidenceCursor,
      next_cursor: request.evidenceCursor ? null : 'more', items: [{ ...item, literal_key, subject_id: id, text, browser_span: span,
        reference: { ...item.reference, span, report_publication: request.baseline.publication_id } }] };
    return page;
  });
  client.evidence.mockImplementation(async ref => findingsSource(ref, { text, browser_span: ref.span }));
  fireEvent.click(await screen.findByRole('button', { name: /phrase 21/ }));
  await screen.findByRole('heading', { name: 'phrase 21' });
  fireEvent.click(screen.getByRole('button', { name: 'Search phrases on this page' }));
  fireEvent.change(screen.getByRole('textbox'), { target: { value: 'PHRASE 2' } });
  fireEvent.click(screen.getByRole('button', { name: 'Next messages' }));
  const message = await screen.findByRole('button', { name: /^Taylor/ });
  expect(screen.getByRole('button', { name: 'Previous messages' })).toHaveProperty('disabled', false);
  fireEvent.click(message);
  expect((await screen.findByRole('article')).querySelector('mark')?.textContent).toBe('phrase 21');
  client.report.mockClear();
  publish();
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  await screen.findByRole('heading', { name: 'phrase 20' });
  expect(screen.getByRole('button', { name: 'Previous messages' })).toHaveProperty('disabled', true);
  expect(client.report).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ subjectId: 20, evidenceCursor: null }), expect.any(AbortSignal));
  expect(client.evidence).toHaveBeenCalledOnce();
});
