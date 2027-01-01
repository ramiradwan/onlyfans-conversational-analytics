import type { Recovery } from '../src/utils/failure';
import { createBridgeTransportStore } from '../src/store/transportStore';
import fs from 'node:fs';
import path from 'node:path';

import { afterEach, describe, expect, it, vi } from 'vitest';

import { reportRequest } from './recurringMentionsFixture';
import { fetchAnalyticsUpdate } from '../src/analytics';
import { createConversationSubjectsClient } from '../src/analytics/conversationSubjects';
import { createFindingsClient, readFindingsPublication } from '../src/analytics/findingsClient';
import { createLiteralsClient } from '../src/analytics/literalsClient';
import { createRecurringMentionsClient } from '../src/analytics/recurringMentions';
import { createMessageApi } from '../src/services/messageApi';
import { createQuestionApi } from '../src/services/questionApi';
import { ResultRead, recoveryOf } from '../src/store/resultRead';
import { findingsAccount, findingsRequest } from '../src/story-only/findingsFixtures';
import { literalsRequest } from '../src/story-only/literalsFixtures';

// Every read whose failure a page shows, and the file that asks for it.
const reads: Record<string, { file: string; read(fetcher: typeof fetch, signal: AbortSignal): Promise<unknown> }> = {
  numbers: { file: 'analytics/analyticsClient.ts', read: (fetcher, signal) => fetchAnalyticsUpdate({ fetcher, signal }) },
  publication: { file: 'analytics/findingsClient.ts', read: (fetcher, signal) => {
    vi.stubGlobal('fetch', fetcher);
    return readFindingsPublication(findingsAccount, signal);
  } },
  topics: { file: 'analytics/findingsClient.ts', read: (fetcher, signal) => createFindingsClient({ fetcher }).read(findingsRequest, signal) },
  phrases: { file: 'analytics/literalsClient.ts', read: (fetcher, signal) => createLiteralsClient({ fetcher }).read(literalsRequest, signal) },
  report: { file: 'analytics/recurringMentions.ts', read: (fetcher, signal) => createRecurringMentionsClient(fetcher).report(reportRequest, signal) },
  'a fan’s topics': { file: 'analytics/conversationSubjects.ts', read: (fetcher, signal) => createConversationSubjectsClient(fetcher).read(
    { account: findingsAccount, conversationId: 'conversation-1' }, signal) },
  questions: { file: 'services/questionApi.ts', read: (fetcher, signal) => createQuestionApi({ fetcher }).catalog(signal) },
  messages: { file: 'services/messageApi.ts', read: (fetcher, signal) => createMessageApi({ fetch: fetcher }).getPage({ conversationId: 'conversation-1', signal }) },
};
// The pages of Settings show their own failures.
const settings = ['services/creatorVaultApi.ts', 'services/historySettingsApi.ts', 'services/textAnalysisApi.ts'];

const root = path.resolve(import.meta.dirname, '../src');
/** The files of the page whose text matches. */
const files = (text: RegExp) => fs.readdirSync(root, { recursive: true, encoding: 'utf8' })
  .filter(file => /\.tsx?$/.test(file) && text.test(fs.readFileSync(path.join(root, file), 'utf8')))
  .map(file => file.replaceAll('\\', '/')).sort();

const status = (code: number, body: unknown = {}) => () => Promise.resolve(Response.json(body, { status: code }));
const text = (body: string) => () => Promise.resolve(new Response(body));
const answers: [string, () => Promise<Response>, Recovery][] = [
  ['no answer', () => Promise.reject(new TypeError('Failed to fetch')), 'repeats'],
  ['400', status(400), 'invalid'],
  ['401', status(401), 'repeats'],
  ['403', status(403), 'none'],
  ['404', status(404), 'none'],
  ['408', status(408), 'repeats'],
  ['409', status(409), 'repeats'],
  ['422', status(422), 'invalid'],
  ['429', status(429), 'repeats'],
  ['500', status(500), 'repeats'],
  ['502 without JSON', () => Promise.resolve(new Response('<html>', { status: 502 })), 'repeats'],
  ['503', status(503), 'repeats'],
  ['cut-off JSON', text('{"publication": {"acc'), 'repeats'],
  ['another shape', text('{}'), 'repeats'],
];
/** Where a client knows more than the status. */
const known: Record<string, Partial<Record<string, Recovery | 'nothing saved'>>> = {
  publication: { 404: 'nothing saved' },
};
const detail = (code: string, more: object = {}) => status(503, { detail: { code, ...more } });
const coded: [string, string, () => Promise<Response>, Recovery][] = [
  ['publication', 'building', detail('analytics_projection_building', { availability: 'building' }), 'repeats'],
  ['topics', 'building', detail('analytics_projection_building'), 'repeats'],
  ['topics', 'a failure that passes', detail('report_expired', { retryable: true }), 'repeats'],
  ['topics', 'a failure that stays', detail('report_expired'), 'repeats'],
  ['topics', 'unavailable for now', detail('analytics_projection_unavailable', { retryable: true }), 'repeats'],
  ['topics', 'unavailable', detail('analytics_projection_unavailable'), 'none'],
  ['phrases', 'building', detail('analytics_projection_building'), 'repeats'],
  ['phrases', 'unreadable results', detail('analytics_literals_invalid'), 'repeats'],
  ['a fan’s topics', 'a newer report', detail('report_publication_changed'), 'repeats'],
];

const outcome = (name: string, answer: () => Promise<Response>, signal = new AbortController().signal) =>
  reads[name].read(vi.fn(answer), signal).then(value => value === null ? 'nothing saved' : value, recoveryOf);

describe('a failed read', () => {
  afterEach(() => { vi.unstubAllGlobals(); vi.useRealTimers(); });

  it.each(answers)('means the same everywhere: %s', async (name, answer, expected) => {
    const found = Object.fromEntries(await Promise.all(Object.keys(reads).map(async read => [read, await outcome(read, answer)])));
    expect(found).toEqual(Object.fromEntries(Object.keys(reads).map(read => [read, known[read]?.[name] ?? expected])));
  });

  it.each(coded)('follows what the service said about %s: %s', async (name, _said, answer, expected) => {
    await expect(outcome(name, answer)).resolves.toBe(expected);
  });

  it('cancels the queued attempt and the sign when the selection changes', async () => {
    vi.useFakeTimers();
    const read = new ResultRead('analytics'), show = vi.fn(), repeat = vi.fn();
    read.failed(new Error(), repeat, show);
    read.reset();
    document.dispatchEvent(new Event('visibilitychange'));
    await vi.advanceTimersByTimeAsync(60_000);
    expect([show.mock.calls.length, repeat.mock.calls.length]).toEqual([0, 0]);
  });

  it('keeps the first failure time, grows the pause to 30 s, and wakes once per return', async () => {
    vi.useFakeTimers();
    const transport = createBridgeTransportStore();
    transport.setConnection('connected');
    const read = new ResultRead('inbox', transport);
    const show = vi.fn(), repeat = vi.fn(), since = Date.now();
    const fail = () => read.failed(new TypeError('no network'), repeat, show);
    for (const [index, delay] of [2, 4, 8, 16, 30, 30].entries()) {
      fail();
      await vi.advanceTimersByTimeAsync(delay * 1000 - 1);
      expect(repeat).toHaveBeenCalledTimes(index);
      if (index) expect(show).toHaveBeenLastCalledWith({ recovery: 'repeats',
        since, next: Date.now() + 1, answer: null });
      await vi.advanceTimersByTimeAsync(1);
      expect(repeat).toHaveBeenCalledTimes(index + 1);
    }
    fail();
    vi.spyOn(document, 'hidden', 'get').mockReturnValueOnce(true).mockReturnValue(false);
    document.dispatchEvent(new Event('visibilitychange'));
    expect(repeat).toHaveBeenCalledTimes(6);
    expect(show.mock.lastCall?.[0].next).toBe(Date.now() + 30_000);
    document.dispatchEvent(new Event('visibilitychange'));
    expect(repeat).toHaveBeenCalledTimes(7);
    expect(show.mock.lastCall?.[0].next).toBe(Date.now());
    document.dispatchEvent(new Event('visibilitychange'));
    await vi.advanceTimersByTimeAsync(60_000);
    expect(repeat).toHaveBeenCalledTimes(7);
    fail();
    transport.setConnection('reconnecting');
    await vi.advanceTimersByTimeAsync(60_000);
    expect(repeat).toHaveBeenCalledTimes(7);
    transport.setConnection('connected');
    expect(repeat).toHaveBeenCalledTimes(8);
    fail();
    expect(show.mock.lastCall?.[0].next).toBe(Date.now() + 2000);
    await vi.advanceTimersByTimeAsync(2000);
    expect(repeat).toHaveBeenCalledTimes(9);
    read.reset();
    vi.restoreAllMocks();
  });

  it('shows no sign for a slow read, then reports its first failure immediately', async () => {
    vi.useFakeTimers();
    const read = new ResultRead('analytics'), show = vi.fn();
    const pending = Promise.withResolvers<never>();
    const result = read.run(new AbortController(), () => pending.promise)
      .catch(error => read.failed(error, vi.fn(), show));
    await vi.advanceTimersByTimeAsync(5000);
    expect(show).not.toHaveBeenCalled();
    pending.reject(new TypeError());
    await result;
    expect(show).toHaveBeenCalledOnce();
    read.reset();
  });

  it.each(Object.keys(reads))('is repeated after its time limit: %s', async name => {
    vi.useFakeTimers();
    const controller = new AbortController();
    const pending = new ResultRead('analytics').run(controller, () => reads[name].read(() => new Promise<Response>(() => {}), controller.signal))
      .catch(recoveryOf);
    await vi.advanceTimersByTimeAsync(12_000);
    await expect(pending).resolves.toBe('repeats');
  });

  it('is told after 3 seconds also when the computer’s clock is set back', async () => {
    vi.useFakeTimers();
    const read = new ResultRead('analytics'), show = vi.fn();
    const attempt = async (): Promise<void> => {
      vi.setSystemTime(0);
      await read.run(new AbortController(), () => Promise.reject(new TypeError('offline')))
        .catch(error => read.failed(error, () => void attempt(), show));
    };
    await attempt();
    await vi.advanceTimersByTimeAsync(2_999);
    expect(show).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    expect(show).toHaveBeenCalledOnce();
    read.reset();
  });

  it('has a place here for every file that reads saved data', () => {
    expect(files(/(?<!function )readStoreData[.(]/))
      .toEqual([...new Set([...Object.values(reads).map(({ file }) => file), ...settings])].sort());
  });

  // The type of its signal sees to it that a read is repeated by `ResultRead`.
  it('is explained by the shared rule wherever it is repeated', () => {
    const repeated = files(/new ResultRead\(/);
    expect(repeated.length).toBeGreaterThan(5);
    expect(repeated.filter(file => !files(/\.failed\(/).includes(file))).toEqual([]);
  });
});
