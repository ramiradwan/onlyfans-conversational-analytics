// @vitest-environment jsdom
import { cleanup, render } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { analyticsUpdateFixture } from './analyticsFixture';
import { literalsServer } from './literalsServerFixture';
import { context } from './questionFixture';
import { AnalyticsClientError, AnalyticsContractError } from '../src/analytics';
import { FindingsClientError } from '../src/analytics/findingsClient';
import type { FindingsDirection } from '../src/analytics/findingsContract';
import { createLiteralsClient } from '../src/analytics/literalsClient';
import { LiteralsContractError } from '../src/analytics/literalsContract';
import type { BridgeTransportState, BridgeTransportStore } from '../src/store/transportStore';
import { ResultSlot } from '../src/components/ui/ResultSlot';
import { acceptReadiness, connectionLost, startReadiness } from '../src/services/startupReadiness';
import { createAnalyticsStore } from '../src/store/analyticsStore';
import { createFindingsStore } from '../src/store/findingsStore';
import { createLiteralsStore } from '../src/store/literalsStore';
import { findingsBaselineFixture, findingsFilteredResponse, findingsResponse, identity } from '../src/story-only/findingsFixtures';
import { literalsResponse } from '../src/story-only/literalsFixtures';
import * as contract from '../src/analytics/questionContract';

const tick = (ms = 0) => vi.advanceTimersByTimeAsync(ms);
const dispose: (() => void)[] = [];
beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal('fetch', vi.fn(() => new Promise(() => {})));
  vi.spyOn(contract, 'expectedAccountRef').mockResolvedValue(identity.account_ref);
  dispose.push(startReadiness(vi.fn(), 'test'));
});
afterEach(() => {
  cleanup();
  while (dispose.length) dispose.pop()!();
  vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.useRealTimers();
});

function workspace() {
  let revision = 2;
  let removals = 0;
  const heads = () => ({ metrics: String(revision), findings: String(revision) });
  const ready = (analytics: 'ready' | 'starting') =>
    acceptReadiness({ binding: 'test', inbox: 'ready', findings: analytics, analytics, removals });
  ready('ready');
  const first = context();
  let state: BridgeTransportState = { ...first, publications: heads(), session: { binding: 'test', connection_id: 'fixture',
    bridge_session_id: 'fixture', creator_account_id: first.creatorAccountId!, negotiated_protocol_version: '2', server_version: 'synthetic' } };
  const subscriptions = new Set<() => void>();
  const source: Pick<BridgeTransportStore, 'getState' | 'subscribe'> = {
    getState: () => state,
    subscribe(listener) { subscriptions.add(listener); return () => { subscriptions.delete(listener); }; },
  };
  const metrics = vi.fn(async () => {
    const value = analyticsUpdateFixture();
    value.graph.node_count = revision + 3;
    value.graph.node_counts_by_kind.message = revision;
    return value;
  });
  const publication = vi.fn(async () => ({ ...identity, publication_revision: revision,
    publication_id: identity.publication_id.slice(0, -8) + revision.toString(16).padStart(8, '0') }));
  const common = { evidence: vi.fn() };
  const topics = vi.fn(async (r: Parameters<typeof findingsResponse>[0]) => r?.category_filter ? findingsFilteredResponse(r) : findingsResponse(r));
  const server = literalsServer();
  const phrases = vi.fn(async (r: Parameters<typeof literalsResponse>[0]) => server.read(r!));
  const summary = createAnalyticsStore({ source, fetchUpdate: metrics, readPublication: publication });
  const findings = createFindingsStore({ ...common, read: topics });
  const literals = createLiteralsStore({ ...common, read: phrases });
  const { actions } = summary.getState();
  const filters: { direction: FindingsDirection } = { direction: 'all' };
  let shown = summary.getState();
  const sync = () => {
    const { publication: current, publicationStatus } = shown;
    const scope = current && { ...findingsBaselineFixture, ...current };
    findings.actions.setContext(scope, state, 'all', null, publicationStatus === 'pending');
    literals.actions.setContext(scope, state, filters.direction);
  };
  // The page passes a new publication on in a render, after every store has cleared.
  const off = summary.subscribe(() => queueMicrotask(() => { shown = summary.getState(); sync(); }));
  void literals.actions.load();
  dispose.push(() => { off(); findings.actions.dispose(); literals.actions.dispose(); actions.deactivate(); });
  function publish() {
    revision++;
    ready('ready');
    state = { ...state, publications: heads() };
    subscriptions.forEach(f => f());
    sync();
  }
  // The first state after a lost connection says how many removals there were. It comes before anything else.
  function reconnect(changed: boolean, removed = false) {
    connectionLost();
    const previous = state;
    state = { ...state, connection: 'reconnecting', readModelState: 'degraded' };
    subscriptions.forEach(f => f());
    sync();
    if (changed) revision++;
    if (removed) removals++;
    ready('ready');
    state = { ...previous, publications: heads() };
    subscriptions.forEach(f => f());
    sync();
  }
  function values() {
    const { state: frame, publication } = summary.getState();
    const { result, retained } = findings.getState();
    return [frame.data && frame.data.graph.nodeCount - 3, publication?.publication_revision,
      (result ?? retained)?.publication.publication_revision, literals.getState().result?.publication.publication_revision];
  }
  function place() {
    const { status, result } = literals.getState();
    return [status, result?.publication.publication_revision, result?.row_page.offset, result?.evidence_page.offset, result?.subject_id];
  }
  async function open(rows: number, quotes: number, phrase: number | null) {
    if (rows) await literals.actions.pageRows(rows);
    if (phrase) await literals.actions.selectValue(phrase, 'synthetic-mention');
    if (quotes) await literals.actions.pageEvidence(quotes);
    expect(place()).toEqual(['ready', revision, rows, quotes, phrase]);
  }
  return { summary, findings, literals, actions, metrics, publication, topics, phrases, publish, reconnect, values, place, open,
    filters, saved: server.saved, remove: () => ready('starting'), revision: () => revision, connection: () => state };
}
const phraseIds = (count: number) => Array.from({ length: count }, (_, index) => index + 2);

it('fills empty places during uninterrupted publications and then catches up', async () => {
  const x = workspace();
  await x.actions.activate();
  await tick();
  x.remove();
  const before = x.metrics.getMockImplementation()!;
  const lookup = x.publication.getMockImplementation()!;
  const held = Promise.withResolvers<void>();
  x.metrics.mockImplementationOnce(async () => { const result = before(); await held.promise; return result; });
  x.publication.mockImplementationOnce(async () => { const result = lookup(); await held.promise; return result; });
  x.publish();
  await tick(2000);
  x.publish();
  await tick(1000);
  const next = Promise.withResolvers<void>();
  x.metrics.mockImplementationOnce(async () => { await next.promise; return before(); });
  x.publication.mockImplementationOnce(async () => { await next.promise; return lookup(); });
  held.resolve();
  await tick(1);
  expect(x.values()).toEqual([3, 3, 3, 3]);
  next.resolve();
  await tick();
  expect(x.values()).toEqual([4, 4, 4, 4]);
});

it.each(['metrics', 'publication', 'topics', 'phrases'] as const)('retries %s quietly, shows the error at three seconds and recovers', async kind => {
  const x = workspace();
  const read = x[kind];
  const success = read.getMockImplementation()!;
  read.mockRejectedValue(new Error('offline'));
  void x.actions.activate();
  const status = () => ({ metrics: x.summary.getState().state.status, publication: x.summary.getState().publicationStatus,
    topics: x.findings.getState().status, phrases: x.literals.getState().status })[kind];
  await tick();
  expect(status()).toBe(kind === 'publication' ? 'pending' : 'loading');
  for (const [i, delay] of [2, 4, 8, 16, 30, 30].entries()) {
    if (i === 1) {
      await tick(999);
      expect(status()).toBe(kind === 'publication' ? 'pending' : 'loading');
      await tick(1);
      expect(status()).toBe(kind === 'publication' ? 'unavailable' : 'error');
    }
    await tick(delay * 1000 - 1 - (i === 1 ? 1000 : 0));
    expect(read).toHaveBeenCalledTimes(i + 1);
    await tick(1);
    expect(read).toHaveBeenCalledTimes(i + 2);
  }
  read.mockImplementation(success as never);
  x.publish();
  await tick(1);
  expect(x.values()).toEqual([3, 3, 3, 3]);
  await tick(60000);
  expect(read).toHaveBeenCalledTimes(8);
});

it.each(['metrics', 'publication', 'topics', 'phrases'] as const)('keeps values on %s timeout and ignores a late answer', async kind => {
  const x = workspace();
  await x.actions.activate();
  await tick();
  const slow = Promise.withResolvers<never>();
  x[kind].mockReturnValueOnce(slow.promise);
  x.publish();
  await tick(13999);
  expect(x.values()).not.toContain(null);
  expect(x.values()).not.toContain(undefined);
  await tick(1);
  expect(x.values()).toEqual([3, 3, 3, 3]);
  slow.reject(new Error('late'));
  await tick(30000);
  expect(x[kind]).toHaveBeenCalledTimes(3);
});

it('keeps all values when a publication lookup fails and stops repeats when the owner leaves', async () => {
  const x = workspace();
  await x.actions.activate();
  await tick();
  x.publication.mockRejectedValue(new Error('offline'));
  x.publish();
  await tick(1);
  expect(x.values().slice(1)).toEqual([2, 2, 2]);
  await tick(2000);
  expect(x.publication).toHaveBeenCalledTimes(3);
  x.actions.deactivate();
  await tick(60000);
  expect(x.publication).toHaveBeenCalledTimes(3);
});

it('repeats unreadable results but stops on an access refusal', async () => {
  const x = workspace();
  x.metrics.mockRejectedValue(new AnalyticsClientError({ status: 403, code: 'denied', message: 'Denied' }));
  x.publication.mockRejectedValue(new AnalyticsContractError('invalid'));
  void x.actions.activate();
  await tick(90000);
  expect(x.metrics).toHaveBeenCalledOnce();
  expect(x.publication).toHaveBeenCalledTimes(7);
});

it('returns to unfiltered phrases once when the selected phrase is gone', async () => {
  const x = workspace();
  await x.actions.activate();
  await tick();
  await x.literals.actions.selectValue(2, 'synthetic-mention');
  const client = createLiteralsClient({ fetcher: async () => Response.json({
    detail: { code: 'analytics_findings_request_invalid' },
  }, { status: 422 }) });
  x.phrases.mockImplementationOnce(input => client.read(input!));
  x.publish();
  await tick(1);
  expect(x.phrases.mock.calls.slice(-2).map(([r]) => r?.subject_id)).toEqual([2, null]);
  expect(x.literals.getState().result?.row_page.items).toHaveLength(2);
  expect(x.literals.getState().result?.publication.publication_revision).toBe(3);
  await x.literals.actions.selectValue(2, 'synthetic-mention');
  const denied = createLiteralsClient({ fetcher: async () => new Response(null, { status: 403 }) });
  x.phrases.mockImplementationOnce(input => denied.read(input!));
  const attempts = x.phrases.mock.calls.length;
  x.publish();
  await tick(60000);
  expect(x.phrases).toHaveBeenCalledTimes(attempts + 1);
  expect(x.literals.getState().result).toBeNull();
});

it.each([
  ['a later page of phrases', 50, 0, null],
  ['a later page of quotes', 0, 50, null],
  ['an open phrase', 0, 0, 2],
  ['a later page of its quotes', 50, 50, 60],
])('keeps %s through updates, a restart and a short disconnect', async (_name, rows, quotes, phrase) => {
  const x = workspace();
  Object.assign(x.saved, { phrases: phraseIds(120), quotes: 120 });
  await x.actions.activate();
  await tick();
  await x.open(rows, quotes, phrase);
  x.publish();
  await tick(1);
  expect(x.place()).toEqual(['ready', 3, rows, quotes, phrase]);
  x.phrases.mockReturnValueOnce(new Promise(() => {}));
  x.publish();
  await tick(1);
  x.publish();
  await tick(1);
  expect(x.place()).toEqual(['ready', 5, rows, quotes, phrase]);
  x.remove();
  x.publish();
  await tick(1);
  expect(x.place()).toEqual(['ready', 6, rows, quotes, phrase]);
  x.reconnect(true);
  await tick(1);
  expect(x.place()).toEqual(['ready', 7, rows, quotes, phrase]);
});

it('keeps a choice that is still opening when an update arrives', async () => {
  const x = workspace();
  await x.actions.activate();
  await tick();
  x.phrases.mockReturnValueOnce(new Promise(() => {}));
  void x.literals.actions.selectValue(3, 'synthetic-mention');
  x.publish();
  await tick(1);
  expect(x.place()).toEqual(['ready', 3, 0, 0, 3]);
});

it.each([
  ['fewer phrases', [50, 0, null], { phrases: phraseIds(30) }],
  ['phrases that end before the page', [50, 0, null], { phrases: phraseIds(50) }],
  ['fewer quotes', [0, 50, null], { quotes: 1, phrases: phraseIds(30) }],
  ['quotes that end before the page', [0, 50, 2], { quotes: 50 }],
  ['no such phrase', [0, 0, 2], { phrases: phraseIds(120).slice(1) }],
] as const)('returns to the first page after an update with %s', async (_name, [rows, quotes, phrase], next) => {
  const x = workspace();
  Object.assign(x.saved, { phrases: phraseIds(120), quotes: 120 });
  await x.actions.activate();
  await tick();
  await x.open(rows, quotes, phrase);
  const attempts = x.phrases.mock.calls.length;
  const seen = new Set<string>();
  const stop = x.literals.subscribe(({ status }) => seen.add(status));
  Object.assign(x.saved, next);
  x.publish();
  await tick(1);
  stop();
  expect(x.place()).toEqual(['ready', 3, 0, 0, null]);
  expect([...seen]).toEqual(['loading', 'ready']);
  expect(x.phrases).toHaveBeenCalledTimes(attempts + 2);
});

it('starts phrases once without the saved normalization when it changes', async () => {
  const x = workspace();
  Object.assign(x.saved, { phrases: phraseIds(120) });
  await x.actions.activate();
  await tick();
  await x.open(50, 0, null);
  for (const [normalization, change] of [['5', x.publish], ['6', () => x.literals.actions.pageRows(50)]] as const) {
    const attempts = x.phrases.mock.calls.length;
    const expected = x.literals.getState().result!.normalization_sha256;
    x.saved.normalization = normalization;
    void change();
    await tick(60000);
    expect(x.phrases.mock.calls.slice(attempts).map(([r]) => [r?.row_offset, r?.expected_normalization_sha256])).toEqual([[50, expected], [0, null]]);
    expect(x.place()).toEqual(['ready', 3, 0, 0, null]);
  }
});

it('opens the first page when a page is turned while phrases start again', async () => {
  const x = workspace();
  Object.assign(x.saved, { phrases: phraseIds(120) });
  await x.actions.activate();
  await tick();
  const attempts = x.phrases.mock.calls.length;
  x.saved.normalization = '5';
  x.phrases.mockImplementationOnce(x.phrases.getMockImplementation()!).mockReturnValueOnce(new Promise(() => {}));
  x.publish();
  await tick(1);
  expect(x.phrases).toHaveBeenCalledTimes(attempts + 2);
  void x.literals.actions.pageRows(50);
  await tick(1);
  expect(x.place()).toEqual(['ready', 3, 0, 0, null]);
});

it('opens the next quotes of a first page that a newer publication replaces', async () => {
  const x = workspace();
  x.saved.quotes = 120;
  const first = Promise.withResolvers<void>();
  const success = x.phrases.getMockImplementation()!;
  x.phrases.mockImplementationOnce(async input => { await first.promise; return success(input); }).mockReturnValueOnce(new Promise(() => {}));
  await x.actions.activate();
  await tick();
  x.publish();
  await tick(1);
  first.resolve();
  await tick();
  expect(x.place()).toEqual(['loading', 2, 0, 0, null]);
  void x.literals.actions.pageEvidence(50);
  await tick(1);
  expect(x.place()).toEqual(['ready', 3, 0, 50, null]);
});

it('does not carry a page to other filters after a restart', async () => {
  const x = workspace();
  Object.assign(x.saved, { phrases: phraseIds(120) });
  await x.actions.activate();
  await tick();
  await x.open(50, 0, null);
  const attempts = x.phrases.mock.calls.length;
  x.remove();
  await tick();
  x.filters.direction = 'inbound';
  x.publish();
  await tick(1);
  expect(x.phrases.mock.calls.slice(attempts).map(([r]) => [r?.direction, r?.row_offset])).toEqual([['inbound', 0]]);
  expect(x.place()).toEqual(['ready', 3, 0, 0, null]);
});

it.each([
  ['another topic', new Error('offline'), 'error'],
  ['the next messages', new FindingsClientError('unavailable', 'Unavailable', 'repeats'), 'unavailable'],
] as const)('shows the error when %s keeps failing', async (choice, error, status) => {
  const x = workspace();
  await x.actions.activate();
  await tick();
  const scope = { ...findingsBaselineFixture, ...x.summary.getState().publication! };
  const topic = { task: 'message_topics', category_id: 'synthetic-topic' } as const;
  x.findings.actions.setContext(scope, x.connection(), 'all', topic);
  await tick();
  expect(x.findings.getState().result?.category_filter).toEqual(topic);
  const success = x.topics.getMockImplementation()!;
  x.topics.mockRejectedValue(error);
  if (choice === 'the next messages') void x.findings.actions.read(50);
  else x.findings.actions.setContext(scope, x.connection(), 'all', { task: 'concept_mentions', category_id: 'synthetic-mention' });
  await tick(2999);
  expect(x.findings.getState().status).toBe('loading');
  await tick(1);
  expect(x.findings.getState()).toMatchObject({ status, result: null });
  x.topics.mockImplementation(success);
  await tick(30000);
  expect(x.findings.getState().status).toBe('ready');
});

it.each([['a chosen phrase', 0, 2], ['the next quotes', 50, null]])('shows the error when %s keeps failing', async (_name, quotes, phrase) => {
  const x = workspace();
  x.saved.quotes = 120;
  await x.actions.activate();
  await tick();
  const success = x.phrases.getMockImplementation()!;
  x.phrases.mockRejectedValue(new Error('offline'));
  x.publish();
  await tick(2999);
  expect(x.literals.getState()).toMatchObject({ status: 'loading', failure: null });
  await tick(48001);
  expect(x.place()).toEqual(['error', 2, 0, 0, null]);
  expect(x.literals.getState().failure?.recovery).toBe('repeats');
  x.phrases.mockImplementation(success);
  await tick(30000);
  expect(x.place()).toEqual(['ready', 3, 0, 0, null]);
  x.phrases.mockRejectedValue(new Error('offline'));
  const { pageEvidence, selectValue } = x.literals.actions;
  void (phrase ? selectValue(phrase, 'synthetic-mention') : pageEvidence(quotes));
  await tick(2999);
  expect(x.literals.getState().status).toBe('loading');
  await tick(1);
  expect(x.literals.getState()).toMatchObject({ status: 'error', result: null });
  x.phrases.mockImplementation(success);
  await tick(30000);
  expect(x.place()).toEqual(['ready', 3, 0, quotes, phrase]);
});

it('keeps the page of phrases that a refresh could not replace, until it returns automatically', async () => {
  const x = workspace();
  Object.assign(x.saved, { phrases: phraseIds(120) });
  await x.actions.activate();
  await tick();
  await x.open(50, 0, null);
  x.phrases.mockRejectedValueOnce(new LiteralsContractError());
  x.publish();
  await tick(1999);
  expect(x.place()).toEqual(['loading', 2, 50, 0, null]);
  await tick(1);
  expect(x.place()).toEqual(['ready', 3, 50, 0, null]);
});

it.each([new FindingsClientError('building', ''), new FindingsClientError('unavailable', '')])('drops the phrases that are gone: $state', async error => {
  const x = workspace();
  await x.actions.activate();
  await tick();
  x.phrases.mockRejectedValue(error);
  x.publish();
  await tick(12000);
  expect(x.literals.getState()).toMatchObject({ status: error.state, result: null });
});

it.each([['B', 'A', 'C'], ['B', 'C'], ['A', 'C']])('restores focus and scroll by name with %s first (case %#)', (...names) => {
  const view = (items: string[]) => <ResultSlot empty={!items.length}>{items.map(name =>
    <div key={name} aria-label={name}><button>{name}</button></div>)}</ResultSlot>;
  const page = render(view(['A', 'B', 'C']));
  const button = page.getByText('B');
  button.focus();
  button.parentElement!.scrollTop = 42;
  page.rerender(view([]));
  page.rerender(view(names));
  expect(document.activeElement).toBe(page.queryByText('B') ?? page.container.firstChild);
  expect(page.getByText('C').parentElement!.scrollTop).toBe(0);
  if (names.includes('B')) expect(page.getByText('B').parentElement!.scrollTop).toBe(42);
});

it('converges after seeded publications, removals, interruptions and failed reads', async () => {
  const x = workspace();
  let seed = 113;
  const random = () => (seed = Math.imul(1664525, seed) + 1013904223 >>> 0) / 2 ** 32;
  function simulate<T extends unknown[], R>(load: (...args: T) => Promise<R>) {
    return async (...args: T) => {
      const result = load(...args);
      const fail = random() < 0.15;
      await new Promise(resolve => setTimeout(resolve, Math.floor(random() * 4000)));
      if (fail) throw new Error('offline');
      return result;
    };
  }
  for (const mock of [x.metrics, x.publication, x.topics, x.phrases]) {
    mock.mockImplementation(simulate(mock.getMockImplementation()! as () => Promise<unknown>) as never);
  }
  let minimum = 0;
  let stale = false;
  const check = () => { if (x.values().some(value => value != null && value < minimum)) stale = true; };
  const stops = [x.summary.subscribe(check), x.findings.subscribe(check), x.literals.subscribe(check)];
  void x.actions.activate();
  for (const start of [113, 2047, 8107, 52737, 94512, 125032, 187121, 218941]) {
    seed = start;
    for (let step = 0; step < 20; step++) {
      const event = random();
      if (event < 0.2) {
        x.remove();
        minimum = x.revision() + 1;
        check();
        await tick(Math.floor(random() * 500));
        x.publish();
      } else if (event < 0.45) {
        const changed = random() < 0.5;
        const removed = changed && random() < 0.5;
        x.reconnect(changed, removed);
        if (removed) minimum = x.revision();
      } else x.publish();
      check();
      await tick(500 + Math.floor(random() * 3500));
    }
    await tick(60000);
    expect(stale, String(start)).toBe(false);
    expect(x.values(), String(start)).toEqual(Array(4).fill(x.revision()));
  }
  stops.forEach(stop => stop());
}, 3000);

it('accepts empty topic and phrase reads before following a newer publication', async () => {
  const x = workspace();
  const first = Promise.withResolvers<void>();
  const newest = Promise.withResolvers<void>();
  for (const [gate, revision] of [[first, 2], [newest, 3]] as const) {
    x.topics.mockImplementationOnce(async input => {
      expect(input?.baseline.publication_revision).toBe(revision);
      await gate.promise;
      return findingsResponse(input);
    });
    x.phrases.mockImplementationOnce(async input => {
      expect(input?.baseline.publication_revision).toBe(revision);
      await gate.promise;
      return literalsResponse(input);
    });
  }
  await x.actions.activate();
  await tick();
  x.publish();
  await tick(1);
  first.resolve();
  await tick(1);
  expect(x.values()).toEqual([3, 3, 2, 2]);
  newest.resolve();
  await tick();
  expect(x.values()).toEqual([3, 3, 3, 3]);
});

it('cancels retries on removal and invalidates a timed-out attempt before it can return', async () => {
  const x = workspace();
  const old = Promise.withResolvers<ReturnType<typeof analyticsUpdateFixture>>();
  x.metrics.mockReturnValueOnce(old.promise);
  x.publication.mockRejectedValueOnce(new Error('offline'));
  void x.actions.activate();
  await tick(1000);
  x.remove();
  await tick(40000);
  expect(x.publication).toHaveBeenCalledOnce();
  x.publish();
  await tick(14001);
  const values = x.values();
  expect(values).toEqual([3, 3, 3, 3]);
  old.resolve(analyticsUpdateFixture());
  await tick(60000);
  expect(x.values()).toEqual(values);
});

it('keeps the original error deadline while failed tables see new publications', async () => {
  const x = workspace();
  x.topics.mockRejectedValue(new Error('offline'));
  x.phrases.mockRejectedValue(new Error('offline'));
  await x.actions.activate();
  for (let n = 0; n < 6; n++) {
    await tick(2000);
    x.publish();
  }
  await tick(1);
  expect(x.findings.getState().status).toBe('error');
  expect(x.literals.getState().status).toBe('error');
});

it('cancels the retry when access becomes unavailable', async () => {
  const x = workspace();
  x.metrics.mockRejectedValue(new Error('offline'));
  x.publication.mockRejectedValue(new Error('offline'));
  await x.actions.activate();
  acceptReadiness({ binding: 'test', inbox: 'ready', findings: 'unavailable', analytics: 'unavailable' });
  await tick(60000);
  expect(x.metrics).toHaveBeenCalledOnce();
  expect(x.publication).toHaveBeenCalledOnce();
});

it.each([
  ['keeps failing', new Error('offline'), 'error', 'repeats'],
  ['isn’t ready', new FindingsClientError('unavailable', 'Unavailable', 'repeats'), 'unavailable', 'repeats'],
  ['can’t be read', new FindingsClientError('error', '', 'repeats'), 'error', 'repeats'],
  ['is refused', new FindingsClientError('error', '', 'invalid'), 'error', 'invalid'],
] as const)('keeps the selected direction when its first read %s', async (_name, error, status, recovery) => {
  const x = workspace();
  await x.actions.activate();
  await tick();
  const success = x.topics.getMockImplementation()!;
  x.topics.mockRejectedValue(error);
  const before = x.topics.mock.calls.length;
  const scope = { ...findingsBaselineFixture, ...x.summary.getState().publication! };
  x.findings.actions.setContext(scope, x.connection(), 'inbound');
  await tick();
  if (recovery === 'repeats') {
    await tick(2999);
    expect(x.findings.getState().status).toBe('loading');
    expect(x.topics.mock.calls.length).toBeGreaterThan(before + 1);
    await tick(1);
  }
  expect(x.findings.getState()).toMatchObject({ status, failure: { recovery }, result: null });
  const attempts = x.topics.mock.calls.length;
  x.topics.mockImplementation(success);
  await tick(60_000);
  if (recovery === 'invalid') expect(x.topics).toHaveBeenCalledTimes(attempts);
  else expect(x.findings.getState().result?.direction).toBe('inbound');
});
