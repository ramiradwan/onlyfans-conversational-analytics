import { acceptReadiness, startReadiness } from '../src/services/startupReadiness';
import { startWith } from './programFixture';
import { webcrypto } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

import { ThemeProvider } from '@mui/material/styles';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ConversationQuestions } from '../src/components/analytics/ConversationQuestions';
import { activityWeekMs, parseQuestionResult, QuestionContractError } from '../src/analytics/questionContract';
import { formatMessageTime } from '../src/analytics/formatAnalytics';
import { localMinute } from '../src/analytics/questionWindow';
import type { QuestionApi } from '../src/services/questionApi';
import { QuestionApiError } from '../src/services/questionApi';
import { createQuestionStore, type QuestionStore } from '../src/store/questionStore';
import type { StateDeltaPayload, StateSnapshotPayload } from '../src/protocol';
import { createBridgeTransportStore, type BridgeTransportStore } from '../src/store/transportStore';
import { theme } from '../src/theme';
import { emptyHeader, PageHeader, pageStatus } from './pageHeader';
import { answer, catalog, context, evidence, NOW, limitedQuestions } from './questionFixture';
import { announcements, longGap, pass } from './renewal';

let controller: QuestionStore;
beforeEach(() => { vi.stubGlobal('crypto', webcrypto); vi.setSystemTime(NOW); });
afterEach(() => { cleanup(); controller?.actions.dispose(); vi.useRealTimers(); vi.unstubAllGlobals(); });
function setup(overrides: Partial<QuestionApi> = {}, bridge?: BridgeTransportStore) {
  const api: QuestionApi = { catalog: vi.fn(async () => catalog), answer: vi.fn(async (p) => answer(p)),
    evidence: vi.fn(async () => evidence()), clear: vi.fn(async () => undefined), ...overrides };
  controller = createQuestionStore(api);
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
    const { api } = setup({}, bridge);
    await run();
    fireEvent.click(screen.getByRole('button', { name: /View source 1/ }));
    const dialog = await screen.findByRole('dialog');
    const history = await within(dialog).findByRole('list');
    const check = vi.mocked(api.evidence).mockClear();
    let pass!: () => void;
    let refuse!: () => void;
    check.mockImplementationOnce(() => new Promise(resolve => { pass = () => resolve(evidence()); }))
      .mockImplementationOnce(() => new Promise((_, reject) => { refuse = () => reject(new QuestionApiError('stale', 'Removed')); }));
    apply(8, { type: 'message.tail.delete', message_id: 'unrelated', conversation_id: 'another-chat' });
    await waitFor(() => expect(check).toHaveBeenCalledOnce());
    expect(dialog.contains(history)).toBe(true);
    apply(9, target === 'conversation' ? { type: 'conversation.delete', conversation_id }
      : { type: 'message.tail.delete', conversation_id, message_id: target === 'quote' ? message_id : 'other-visible' });
    expect(dialog.querySelector('blockquote, ol')).toBeNull();
    expect(check.mock.calls[0][1]?.aborted).toBe(true);
    await act(async () => pass());
    expect(dialog.querySelector('blockquote, ol')).toBeNull();
    await act(async () => refuse());
    expect(await within(dialog).findByText('This message is no longer available.')).toBeTruthy();
    expect(dialog.querySelector('blockquote, ol')).toBeNull();
    expect(controller.getState().result).toBeTruthy();
  });

  it('dates a row answer by its cutoff', async () => {
    const value = answer();
    setup({ answer: async () => value });
    await run();
    expect(screen.getByText('Messages up to ' + formatMessageTime(value.question.cutoff) + '.')).toBeTruthy();
    expect(screen.getByText('No later reply')).toBeTruthy();
  });
  it('shows startup before the wait for the first saved results', async () => {
    const stop = startWith({ inbox: 'starting', findings: 'starting', analytics: 'starting' });
    try {
      setup();
      act(() => controller.actions.setContext({ ...context(), connection: 'connecting', readModelState: 'loading',
        projection: { ...context().projection, projected_revision: 0, projected_at: null, status: 'pending', reason: 'projection_lag' } }));
      expect(pageStatus()).toMatchObject({ label: 'Getting your analytics ready…', sentence: 'You can run a question after that.' });
      expect(screen.queryByText(/Questions are unavailable/)).toBeNull();
    } finally { act(stop); }
    expect(screen.getByText('Questions aren’t ready yet.')).toBeTruthy();
  });
  it('keeps the feedback row in place and leaves exception text out of the page', async () => {
    const message = 'Try a shorter range. '.repeat(30).trim();
    setup({ answer: async () => { throw new QuestionApiError('error', message); } });
    const run = screen.getByRole('button', { name: 'Run question' }) as HTMLButtonElement;
    await waitFor(() => expect(run.disabled).toBe(false));
    const status = document.querySelector<HTMLElement>('[data-question-status]')!;
    const height = getComputedStyle(status).height;
    fireEvent.click(run);
    await screen.findByRole('button', { name: /The answer couldn’t load/ }, { timeout: 5000 });
    expect(screen.queryByText(message)).toBeNull();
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
    await within(dialog).findByText('Synthetic');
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
    const page = evidence();
    page.items[1].stored_version_kept = true;
    const { api, update } = setup({ evidence: vi.fn().mockResolvedValue(page) });
    await run();
    expect(screen.getByRole('table', { name: 'Conversation question results' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /View source 1/ }));
    const dialog = await screen.findByRole('dialog');
    await within(dialog).findByText('Synthetic');
    expect(dialog.querySelector('img')).toBeNull();
    expect(within(dialog).getByRole('link', { name: 'Open chat' }).getAttribute('href')).toBe('/inbox?conversation=synthetic-chat&message=synthetic-message');
    expect(api.evidence).toHaveBeenCalledOnce();
    const neighbor = await within(dialog).findByText('Synthetic saved conversation');
    expect(within(dialog).getByRole('note').closest('li')).toBe(neighbor.closest('li'));
    const updated = structuredClone(page);
    updated.items[0].stored_version_kept = true;
    vi.mocked(api.evidence).mockResolvedValue(updated);
    act(() => update({ ...context(), viewRevision: 8 }));
    await waitFor(() => expect(within(dialog).getAllByRole('note')).toHaveLength(2));
    expect(within(dialog).getByText('Synthetic').closest('li')?.querySelector('[role=note]')).toBeTruthy();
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
    await screen.findByRole('button', { name: /The answer couldn’t load/ }, { timeout: 5000 });
    expect(screen.queryByText(/Synthetic .* message/)).toBeNull();
    expect(screen.queryByRole('table')).toBeNull();
  });
  it('clears source text and results immediately after the account changes', async () => {
    const { update } = setup(); await run();
    fireEvent.click(screen.getByRole('button', { name: /View source 1/ }));
    await screen.findByText('Synthetic');
    act(() => update({ ...context(), creatorAccountId: 'synthetic-other' }));
    await waitFor(() => expect(screen.queryByText('Synthetic')).toBeNull());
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
    const notice = 'You can’t run a question right now.';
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

it('says it when questions aren’t available for the account and offers nothing', async () => {
  const { api } = setup({ catalog: vi.fn(async () => { throw Object.assign(new QuestionApiError('unavailable', 'Synthetic refusal'), { status: 403 }); }) });
  expect(await screen.findByText('Questions aren’t available for this account.')).toBeTruthy();
  expect(screen.queryByRole('alert')).toBeNull();
  expect(screen.getByRole('button', { name: 'Run question' }).hasAttribute('disabled')).toBe(true);
  expect(document.querySelector('[data-phase], [data-placeholder]')).toBeNull();
  expect(api.catalog).toHaveBeenCalledOnce();
});

it('reads the list again by itself and says so only when that lasts', async () => {
  vi.useFakeTimers(); vi.setSystemTime(NOW);
  let fails = true;
  const { api } = setup({ catalog: vi.fn(async () => {
    if (fails) throw new QuestionApiError('error', 'Synthetic failure');
    return catalog;
  }) });
  await pass(2000);
  expect(screen.getByText('Loading available questions…')).toBeTruthy();
  const start = screen.getByLabelText<HTMLInputElement>('Start date');
  start.focus();
  // A change in the form leaves the read of the list alone.
  fireEvent.change(start, { target: { value: '2026-09-16' } });
  await pass(1000);
  expect(screen.getByRole('button', { name: /Questions couldn’t load/ })).toBeTruthy();
  expect(screen.getByRole<HTMLButtonElement>('button', { name: 'Run question' }).disabled).toBe(true);
  expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
  expect(pageStatus().label).toBe('');
  const before = vi.mocked(api.catalog).mock.calls.length;
  fails = false;
  await pass(30_000);
  expect(api.catalog).toHaveBeenCalledTimes(before + 1);
  expect(screen.queryByText(/couldn’t load/)).toBeNull();
  expect((screen.getByRole('button', { name: 'Run question' }) as HTMLButtonElement).disabled).toBe(false);
  expect([document.activeElement, start.value]).toEqual([start, '2026-09-16']);
});

it('asks for an unreadable list again by itself', async () => {
  vi.useFakeTimers(); vi.setSystemTime(NOW);
  const { api } = setup({ catalog: vi.fn<QuestionApi['catalog']>().mockRejectedValueOnce(new QuestionContractError()).mockResolvedValue(catalog) });
  await pass(0);
  expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
  await pass(2000);
  expect(api.catalog).toHaveBeenCalledTimes(2);
  expect(screen.queryByRole('alert')).toBeNull();
  expect((screen.getByRole('button', { name: 'Run question' }) as HTMLButtonElement).disabled).toBe(false);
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
  vi.useFakeTimers(); vi.setSystemTime(NOW);
  fireEvent.click(screen.getByRole('button', { name: /View source 1/ }));
  await pass(3000);
  expect(screen.getByRole('button', { name: /This message couldn’t load/ })).toBeTruthy();
  expect(controller.getState().result).not.toBeNull();
  expect(controller.getState().source).toBeNull();
  expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
});

it('rechecks the same source after one retry', async () => {
  const request = vi.fn<QuestionApi['evidence']>().mockImplementationOnce(limitedQuestions.evidence).mockResolvedValueOnce(evidence());
  setup({ evidence: request });
  await run();
  vi.useFakeTimers(); vi.setSystemTime(NOW);
  fireEvent.click(screen.getByRole('button', { name: /View source 1/ }));
  await pass(2000);
  vi.useRealTimers();
  expect(await screen.findByRole('dialog', { name: 'Riley Morgan' })).toBeTruthy();
  expect(request.mock.calls.map(([ref]) => ref)).toEqual(Array(2).fill(evidence().reference));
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
    expect(document.activeElement?.querySelector('[data-read=resting]')).toBeTruthy();
    act(() => stop.push());
    expect((await screen.findByRole('listbox')).contains(document.activeElement)).toBe(true);
  } finally { cleanup(); act(stop); }
});

it('opens a message with the analytics store independently of the inbox', async () => {
  const second = Promise.withResolvers<ReturnType<typeof evidence>>();
  setup({ evidence: vi.fn().mockReturnValueOnce(second.promise) });
  await run();
  fireEvent.click(screen.getByRole('button', { name: /View source 1/ }));
  let stop!: () => void;
  act(() => { stop = startWith({ inbox: 'starting', findings: 'unavailable', analytics: 'ready' }); });
  try {
    const dialog = within(screen.getByRole('dialog'));
    expect(dialog.getByText('Opening message…')).toBeTruthy();
    await act(async () => { second.resolve(evidence()); });
    expect(dialog.getByText('Synthetic saved conversation')).toBeTruthy();
  } finally { act(stop); }
});
