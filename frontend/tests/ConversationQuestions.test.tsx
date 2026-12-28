import { acceptReadiness, startReadiness } from '../src/services/startupReadiness';
import { startWith } from './programFixture';
import { webcrypto } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

import { ThemeProvider } from '@mui/material/styles';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ConversationQuestions } from '../src/components/analytics/ConversationQuestions';
import { activityWeekMs, parseQuestionResult } from '../src/analytics/questionContract';
import { formatMessageTime } from '../src/analytics/formatAnalytics';
import { localMinute } from '../src/analytics/questionWindow';
import type { QuestionApi } from '../src/services/questionApi';
import { QuestionApiError } from '../src/services/questionApi';
import { createQuestionStore, type QuestionStore } from '../src/store/questionStore';
import type { StateDeltaPayload, StateSnapshotPayload } from '../src/protocol';
import { createBridgeTransportStore, type BridgeTransportStore } from '../src/store/transportStore';
import { theme } from '../src/theme';
import { PageHeader, pageStatus } from './pageHeader';
import { answer, catalog, context, evidence, NOW, thread, limitedQuestions } from './questionFixture';
import { announcements, longGap, pass } from './renewal';

let controller: QuestionStore;
beforeEach(() => { vi.stubGlobal('crypto', webcrypto); vi.setSystemTime(NOW); });
afterEach(() => { cleanup(); controller?.actions.dispose(); vi.useRealTimers(); vi.unstubAllGlobals(); });
function setup(overrides: Partial<QuestionApi> = {}, getPage = vi.fn(async () => thread()), bridge?: BridgeTransportStore) {
  const api: QuestionApi = { catalog: vi.fn(async () => catalog), answer: vi.fn(async (p) => answer(p)),
    evidence: vi.fn(async () => evidence()), clear: vi.fn(async () => undefined), ...overrides };
  controller = createQuestionStore(api, { getPage });
  let state = context();
  const listeners = new Set<() => void>();
  const transport = { getState: () => state, subscribe: (listener: () => void) => {
    listeners.add(listener); return () => { listeners.delete(listener); };
  } };
  render(<ThemeProvider theme={theme} defaultMode="light"><PageHeader /><ConversationQuestions controller={controller} transport={bridge ?? transport} /></ThemeProvider>);
  return { api, update: (next: typeof state) => { state = next; listeners.forEach((listener) => listener()); } };
}
const canRun = () => waitFor(() => expect((screen.getByRole('button', { name: 'Run question' }) as HTMLButtonElement).disabled).toBe(false));
async function run() {
  await canRun();
  fireEvent.click(screen.getByRole('button', { name: 'Run question' }));
  await screen.findByText(/^Messages up to /);
}
describe('Conversation questions', () => {
  it.each(['quote', 'history', 'conversation'])('hides a deleted %s immediately even without an inbox page', async target => {
    const bridge = createBridgeTransportStore();
    const file = resolve(process.cwd(), '../shared/fixtures/protocol/v2/state.snapshot.json');
    const snapshot: StateSnapshotPayload = JSON.parse(readFileSync(file, 'utf8')).payload;
    const { conversation_id, message_id } = evidence().location;
    snapshot.creator_account_id = context().creatorAccountId;
    snapshot.view_revision = 7;
    snapshot.projection = context().projection;
    snapshot.conversations[0].conversation_id = conversation_id;
    bridge.bindAccount(snapshot.creator_account_id);
    bridge.setConnection('connected');
    expect(bridge.applySnapshot(snapshot)).toBe(true);
    function apply(view_revision: number, change: StateDeltaPayload['changes'][number]) {
      act(() => {
        controller.actions.setContext({ ...bridge.getState(), viewRevision: view_revision, dataRevision: view_revision }, [change]);
      });
    }
    const page = thread();
    page.items[0].message_id = 'other-visible';
    const { api } = setup({}, vi.fn(async () => page), bridge);
    await run();
    fireEvent.click(screen.getByRole('button', { name: /View source 1/ }));
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(await within(dialog).findByRole('button', { name: 'Open conversation' }));
    const history = await within(dialog).findByRole('list', { name: 'Saved messages' });
    const check = vi.mocked(api.evidence).mockClear();
    let pass!: () => void;
    let refuse!: () => void;
    check.mockImplementationOnce(() => new Promise(resolve => { pass = () => resolve(evidence()); }))
      .mockImplementationOnce(() => new Promise((_, reject) => { refuse = () => reject(new Error()); }));
    apply(8, { type: 'message.tail.delete', conversation_id, message_id: 'unrelated' });
    await waitFor(() => expect(check).toHaveBeenCalledOnce());
    expect(dialog.contains(history)).toBe(true);
    apply(9, target === 'conversation' ? { type: 'conversation.delete', conversation_id }
      : { type: 'message.tail.delete', conversation_id, message_id: target === 'quote' ? message_id : page.items[0].message_id });
    expect(dialog.querySelector('blockquote, ol')).toBeNull();
    expect(check.mock.calls[0][1]?.aborted).toBe(true);
    await act(async () => pass());
    expect(dialog.querySelector('blockquote, ol')).toBeNull();
    await act(async () => refuse());
    expect(await within(dialog).findByText('We couldn’t open this quote.')).toBeTruthy();
    expect(dialog.querySelector('blockquote, ol')).toBeNull();
    expect(controller.getState().result).toBeTruthy();
  });

  it.each([true, false])('dates the answer by the earlier instant, published first %s', async publishedFirst => {
    const value = answer();
    if (!('derived_at' in value.question.snapshot)) throw new Error('Expected published fixture');
    if (!publishedFirst) value.question.snapshot.derived_at = '2026-09-19T13:00:00Z';
    setup({ answer: async () => value });
    await run();
    const instant = publishedFirst ? value.question.snapshot.derived_at : value.question.cutoff;
    expect(screen.getByText('Messages up to ' + formatMessageTime(instant) + '.')).toBeTruthy();
    expect(screen.getByText('No later reply')).toBeTruthy();
  });
  it('dates a row answer by its cutoff', async () => {
    const value = answer();
    const { account_ref, source_revision, source_message_count, retention_due_at } = value.question.snapshot;
    value.question.snapshot = { account_ref, source_revision, source_message_count, retention_due_at,
      source_snapshot_digest: value.question.definition_digest };
    setup({ answer: async () => value });
    await run();
    expect(screen.getByText('Messages up to ' + formatMessageTime(value.question.cutoff) + '.')).toBeTruthy();
  });
  it('shows startup first and then explains that the app is connecting', async () => {
    const stop = startWith({ inbox: 'starting', findings: 'starting', analytics: 'starting' });
    try {
      setup();
      act(() => controller.actions.setContext({ ...context(), connection: 'connecting', readModelState: 'loading' }));
      expect(pageStatus()).toMatchObject({ label: 'Getting your analytics ready…', sentence: 'You can run a question after that.' });
      expect(screen.queryByText(/Questions are unavailable/)).toBeNull();
    } finally { act(stop); }
    expect(screen.getByText('Questions are unavailable while the app connects.')).toBeTruthy();
  });
  it('clips long errors in the same fixed status row without scrolling', async () => {
    const message = 'Try a shorter range. '.repeat(30).trim();
    setup({ answer: async () => { throw new QuestionApiError('error', message); } });
    const run = screen.getByRole('button', { name: 'Run question' }) as HTMLButtonElement;
    await waitFor(() => expect(run.disabled).toBe(false));
    const status = document.querySelector<HTMLElement>('[data-question-status]')!;
    const height = getComputedStyle(status).height;
    fireEvent.click(run);
    await screen.findByText(message);
    expect(document.querySelector('[data-question-status]')).toBe(status);
    expect(getComputedStyle(status).height).toBe(height);
    expect(getComputedStyle(status).overflow).toBe('clip');
  });
  it('says once that it checks again while the results are renewed, and doesn’t repeat them', async () => {
    vi.stubGlobal('fetch', vi.fn(() => new Promise(() => {})));
    const stop = startReadiness(vi.fn(), 'scope');
    const publish = (analytics: 'ready' | 'starting') => acceptReadiness({ binding: 'scope', inbox: 'ready', findings: analytics, analytics });
    publish('ready');
    const heard = announcements();
    try {
      setup();
      await run();
      heard.said.length = 0;
      vi.useFakeTimers({ now: Date.parse(NOW) });
      act(() => { publish('starting'); });
      await longGap('Checking saved conversations…', heard.said);
      act(() => { publish('ready'); });
      await pass(1000);
      expect(screen.getByText(/^Messages up to /)).toBeTruthy();
      expect(heard.said).toEqual(['Checking saved conversations…']);
    } finally { vi.useRealTimers(); heard.stop(); cleanup(); stop(); }
  });
  it('announces checking a question only once', async () => {
    setup({ answer: () => new Promise(() => {}) });
    const run = screen.getByRole('button', { name: 'Run question' }) as HTMLButtonElement;
    await waitFor(() => expect(run.disabled).toBe(false));
    const live = document.querySelector('[data-question-status]');
    fireEvent.click(run);
    expect(screen.getAllByText('Checking saved conversations…')).toHaveLength(1);
    expect(document.querySelector('[data-question-status]')).toBe(live);
  });
  it('follows new coverage until a comparison time is chosen', async () => {
    const { update } = setup();
    const initial = context();
    initial.coverage.as_of = '2026-09-10T12:00:00Z';
    act(() => update(initial));
    await canRun();
    fireEvent.mouseDown(screen.getByRole('combobox', { name: 'Question' }));
    fireEvent.click(screen.getByRole('option', { name: 'Conversations going quiet' }));
    const field = screen.getByLabelText('Compare through') as HTMLInputElement;
    expect(field.value).toBe(localMinute(new Date(initial.coverage.as_of)));
    const prove = (proven_until: string) => act(() => update({ ...initial, catchupFreshness: {
      status: 'current', reason: 'chats_unreadable', unreadable_chats: 1, proven_until, check_id: null,
      gap_epoch: 0, uncertain_since: null, observing_since: null, last_closed_at: NOW.toISOString(), evaluated_at: NOW.toISOString(),
    } }));
    const advanced = '2026-09-16T08:13:59Z';
    prove(advanced);
    expect(field.value).toBe(localMinute(new Date(advanced)));
    const chosen = '2026-09-14T09:30';
    fireEvent.change(field, { target: { value: chosen } });
    prove(NOW.toISOString());
    expect(field.value).toBe(chosen);
  });
  it('compares two fixed weeks, opens the saved source and clears it on an account switch', async () => {
    const { update } = setup({ answer: async (p) => {
      expect(p.question).toBe('participant_activity_decline.v1');
      expect(p.cutoff).toBe(p.end);
      expect(Date.parse(p.end) - Date.parse(p.start)).toBe(2 * activityWeekMs);
      const value = answer(p);
      value.question.snapshot.source_message_count = 9;
      const first = value.page.rows[0];
      value.page.rows = [{ ...first, reason: 'participant_activity_decline', coverage: 'complete',
        earlier_messages: 6, recent_messages: 3, evidence_truncated: false,
        evidence: [...first.evidence, { ...first.evidence[0], message_ref: `m1:${'3'.repeat(64)}`, sent_at: p.start }] }];
      return parseQuestionResult(value, p);
    } });
    await canRun();
    fireEvent.mouseDown(screen.getByRole('combobox', { name: 'Question' }));
    fireEvent.click(screen.getByRole('option', { name: 'Conversations going quiet' }));
    expect(screen.getByLabelText('Compare through')).toBeTruthy();
    expect(screen.queryByLabelText('Start date')).toBeNull();
    await run();
    const table = screen.getByRole('table', { name: 'Conversation question results' });
    for (const count of ['6', '3']) expect(within(table).getByRole('cell', { name: count })).toBeTruthy();
    fireEvent.click(within(table).getByRole('button', { name: 'Recent week message' }));
    const dialog = await screen.findByRole('dialog');
    await within(dialog).findByText(evidence().text);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Open conversation' }));
    await within(dialog).findByText('Synthetic saved conversation');
    act(() => update({ ...context(), creatorAccountId: 'another-fictional-account' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(screen.queryByRole('table')).toBeNull();
  });
  it('shows dates and only the questions that can be asked', async () => {
    setup();
    expect(screen.getByLabelText('Start date')).toBeTruthy();
    await canRun();
    fireEvent.mouseDown(screen.getByRole('combobox', { name: 'Question' }));
    const enabled = catalog.questions.filter(question => question.enabled);
    expect(enabled.length).toBeLessThan(catalog.questions.length);
    expect(screen.getAllByRole('option')).toHaveLength(enabled.length);
    expect(screen.queryByRole('option', { name: /Pricing discussions/ })).toBeNull();
  });
  it('shows paginated results and opens source text and the saved conversation', async () => {
    const page = thread();
    page.items[0].text = evidence().text;
    page.items.push({ ...page.items[0], message_id: 'another', text: 'Synthetic saved conversation', stored_version_kept: true });
    const { api, update } = setup({}, vi.fn(async () => page));
    await run();
    expect(screen.getByRole('table', { name: 'Conversation question results' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /View source 1/ }));
    const dialog = await screen.findByRole('dialog');
    await within(dialog).findByText(evidence().text);
    expect(dialog.querySelector('img')).toBeNull();
    expect(within(dialog).queryByRole('note')).toBeNull();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Open conversation' }));
    const neighbor = await within(dialog).findByText('Synthetic saved conversation');
    expect(within(dialog).getByRole('note').closest('li')).toBe(neighbor.closest('li'));
    vi.mocked(api.evidence).mockResolvedValue({ ...evidence(), stored_version_kept: true });
    act(() => update({ ...context(), viewRevision: 8 }));
    await waitFor(() => expect(within(dialog).getAllByRole('note')).toHaveLength(3));
    expect(within(dialog).getByRole('blockquote').textContent).toBe(evidence().text);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });
  it('distinguishes unknown reply status from an empty match list', async () => {
    setup({ answer: async (p) => { const value = answer(p); value.page.rows = []; value.page.undetermined_conversation_count = 1; value.page.total_matching_conversations = 0; return value; } });
    await run();
    expect(screen.getByText(/Reply status could not be determined/)).toBeTruthy();
    expect(screen.getByText('No confirmed matches.')).toBeTruthy();
    expect(screen.queryByText('No matches in the messages read.')).toBeNull();
  });
  it('shows an honest empty state when no conversations match', async () => {
    setup({ answer: async (p) => { const value = answer(p); value.page.rows = []; value.page.total_matching_conversations = 0; return value; } });
    await run(); expect(screen.getByText('No matches in the messages read.')).toBeTruthy();
  });
  it.each(['building', 'unavailable', 'error'] as const)('shows the %s state without old results', async (state) => {
    setup({ answer: async () => { throw new QuestionApiError(state, `Synthetic ${state} message`); } });
    await waitFor(() => expect((screen.getByRole('button', { name: 'Run question' }) as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(screen.getByRole('button', { name: 'Run question' }));
    await screen.findByText(`Synthetic ${state} message`);
    expect(screen.queryByRole('table')).toBeNull();
  });
  it('clears source text and results immediately after the account changes', async () => {
    const { update } = setup(); await run();
    fireEvent.click(screen.getByRole('button', { name: /View source 1/ }));
    await screen.findByText(evidence().text);
    act(() => update({ ...context(), creatorAccountId: 'synthetic-other' }));
    await waitFor(() => expect(screen.queryByText(evidence().text)).toBeNull());
    expect(screen.queryByRole('table')).toBeNull();
  });
  it('shows reconnect status even while dates are invalid or changing', async () => {
    setup(); await run();
    fireEvent.change(screen.getByLabelText('Start date'), { target: { value: '2026-09-19' } });
    fireEvent.change(screen.getByLabelText('End date'), { target: { value: '2026-09-18' } });
    const button = screen.getByRole('button', { name: 'Run question' }) as HTMLButtonElement;
    fireEvent.click(button);
    expect(screen.getByText(/Choose an end date/)).toBeTruthy();
    act(() => controller.actions.setContext({ ...context(), connection: 'disconnected' }));
    expect(button.disabled).toBe(true);
    const notice = 'Questions are unavailable while the app connects.';
    expect(screen.getByText(notice)).toBeTruthy();
    fireEvent.change(screen.getByLabelText('Start date'), { target: { value: '2026-09-16' } });
    expect(screen.getByText(notice)).toBeTruthy();
  });
  it('clears results when dates change and displays invalid-range guidance', async () => {
    setup(); await run();
    fireEvent.change(screen.getByLabelText('Start date'), { target: { value: '2026-09-19' } });
    fireEvent.change(screen.getByLabelText('End date'), { target: { value: '2026-09-18' } });
    expect(screen.queryByRole('table')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Run question' }));
    expect(screen.getByText(/Choose an end date/)).toBeTruthy();
  });
});

it('shows unavailable questions without old results', async () => {
  setup({ catalog: async () => { throw new QuestionApiError('unavailable', 'Questions are unavailable.'); } });
  await screen.findByText('Questions are unavailable.');
  expect(screen.queryByRole('table')).toBeNull();
  expect(screen.getByRole('button', { name: 'Try again' })).toBeTruthy();
});

it('keeps question controls separate from the summary charts', async () => {
  const { AnalyticsPresentation } = await import('../src/components/analytics/AnalyticsPresentation');
  render(<ThemeProvider theme={theme} defaultMode="light"><AnalyticsPresentation
    state={{ status: 'unavailable', data: null, isRefreshing: false, message: 'Not yet available' }}
    dateRange={{ startDate: '', endDate: '' }} onDateRangeChange={() => undefined}
    questions={<div>Isolated question controls</div>}
  /></ThemeProvider>);
  expect(screen.queryByText('Isolated question controls')).toBeNull();
  fireEvent.click(screen.getByRole('tab', { name: 'Conversation questions' }));
  expect(screen.getByText('Isolated question controls')).toBeTruthy();
  fireEvent.click(screen.getByRole('tab', { name: 'Summary' }));
  expect(screen.queryByText('Isolated question controls')).toBeNull();
});

it('keeps question results available for another attempt after a quote timeout', async () => {
  setup({ evidence: limitedQuestions.evidence });
  await run();
  fireEvent.click(screen.getByRole('button', { name: /View source 1/ }));
  expect(await screen.findByText('Opening this quote took too long. Try again.')).toBeTruthy();
  expect(controller.getState().result).not.toBeNull();
  expect(controller.getState().source).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
  expect(await screen.findByText('This quote can’t be opened right now.')).toBeTruthy();
  expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
});

it('rechecks the same source and resumes opening the conversation after one retry', async () => {
  const request = vi.fn<QuestionApi['evidence']>().mockResolvedValueOnce(evidence())
    .mockImplementationOnce(limitedQuestions.evidence).mockResolvedValueOnce(evidence());
  setup({ evidence: request });
  await run();
  fireEvent.click(screen.getByRole('button', { name: /View source 1/ }));
  fireEvent.click(await screen.findByRole('button', { name: 'Open conversation' }));
  fireEvent.click(await screen.findByRole('button', { name: 'Try again' }));
  expect(await screen.findByRole('heading', { name: 'Saved messages' })).toBeTruthy();
  expect(request.mock.calls.map(([ref]) => ref)).toEqual(Array(3).fill(evidence().reference));
});

it('takes the open list of questions away under a failure and brings it back after it', async () => {
  const stop = startWith();
  try {
    setup();
    const field = screen.getByRole('combobox', { name: 'Question' });
    act(() => field.focus());
    fireEvent.mouseDown(field);
    expect(screen.getByRole('listbox')).toBeTruthy();
    act(() => stop.push({ analytics: 'unavailable' }));
    await waitFor(() => expect(screen.queryByRole('listbox')).toBeNull());
    expect(document.activeElement!.contains(screen.getByRole('alert'))).toBe(true);
    act(() => stop.push());
    expect((await screen.findByRole('listbox')).contains(document.activeElement)).toBe(true);
  } finally { cleanup(); act(stop); }
});

it('announces the store for the current conversation read phase', async () => {
  let finish!: (value: ReturnType<typeof evidence>) => void;
  const second = new Promise<ReturnType<typeof evidence>>(resolve => { finish = resolve; });
  setup({ evidence: vi.fn().mockResolvedValueOnce(evidence()).mockReturnValueOnce(second) },
    vi.fn(() => new Promise<ReturnType<typeof thread>>(() => {})));
  await run();
  fireEvent.click(screen.getByRole('button', { name: /View source 1/ }));
  fireEvent.click(await screen.findByRole('button', { name: 'Open conversation' }));
  let stop!: () => void;
  act(() => { stop = startWith({ inbox: 'starting', findings: 'unavailable', analytics: 'unavailable' }); });
  try {
    const dialog = within(screen.getByRole('dialog'));
    expect(dialog.getByText(/couldn’t open your analytics/)).toBeTruthy();
    expect(dialog.queryByText('Opening your inbox…')).toBeNull();
    expect(dialog.queryByText('Loading saved messages…')).toBeNull();
    await act(async () => { finish(evidence()); });
    expect(dialog.getByText('Opening your inbox…')).toBeTruthy();
    expect(dialog.queryByText(/couldn’t open your analytics/)).toBeNull();
  } finally { act(stop); }
});
