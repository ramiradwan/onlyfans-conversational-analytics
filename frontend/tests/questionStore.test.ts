import { webcrypto } from 'node:crypto';

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { startWith } from './programFixture';
import { QuestionContractError } from '../src/analytics/questionContract';
import type { QuestionResult } from '../src/analytics/questionContract';
import { acceptReadiness, connectionLost, startReadiness } from '../src/services/startupReadiness';
import { createQuestionApi, QuestionApiError, type QuestionApi } from '../src/services/questionApi';
import { createQuestionStore, type QuestionStore } from '../src/store/questionStore';
import { answer, catalog, context, evidence, NOW, plan } from './questionFixture';

let controller: QuestionStore;
beforeEach(() => { vi.stubGlobal('crypto', webcrypto); vi.useFakeTimers(); vi.setSystemTime(NOW); });
afterEach(() => { controller?.actions.dispose(); vi.useRealTimers(); vi.unstubAllGlobals(); });
async function setup(overrides: Partial<QuestionApi> = {}) {
  const api: QuestionApi = { catalog: vi.fn(async () => catalog), answer: vi.fn(async (p) => answer(p)),
    evidence: vi.fn(async () => evidence()), clear: vi.fn(async () => undefined), ...overrides };
  controller = createQuestionStore(api);
  controller.actions.setContext(context());
  // The list of questions has come.
  await vi.advanceTimersByTimeAsync(0);
  return { api };
}
describe('The list of questions', () => {
  const failure = () => new QuestionApiError('error', 'Synthetic failure');
  const reads = (api: QuestionApi) => vi.mocked(api.catalog).mock.calls.length;
  const lost = (at = context()) => ({ ...at, connection: 'disconnected' as typeof at.connection });
  const list = () => [controller.getState().catalog, controller.getState().failure?.recovery ?? null];

  it('is asked for again until it comes, and only then no more', async () => {
    const { api } = await setup({ catalog: vi.fn<QuestionApi['catalog']>().mockRejectedValueOnce(failure()).mockRejectedValueOnce(failure()).mockResolvedValue(catalog) });
    await vi.advanceTimersByTimeAsync(5999);
    expect([reads(api), ...list()]).toEqual([2, null, 'repeats']);
    await vi.advanceTimersByTimeAsync(1);
    expect([reads(api), ...list()]).toEqual([3, catalog, null]);
    await vi.advanceTimersByTimeAsync(120_000);
    expect(reads(api)).toBe(3);
  });

  it('isn’t asked for without a connection, and is once it’s back', async () => {
    const { api } = await setup({ catalog: vi.fn<QuestionApi['catalog']>().mockRejectedValue(failure()) });
    await vi.advanceTimersByTimeAsync(12_000);
    expect(list()).toEqual([null, 'repeats']);
    const before = reads(api);
    controller.actions.setContext(lost());
    expect(list()).toEqual([null, null]);
    await vi.advanceTimersByTimeAsync(120_000);
    expect(reads(api)).toBe(before);
    vi.mocked(api.catalog).mockResolvedValue(catalog);
    controller.actions.setContext(context());
    await vi.advanceTimersByTimeAsync(0);
    expect([reads(api), ...list()]).toEqual([before + 1, catalog, null]);
  });

  it('of the last account doesn’t come under the next one', async () => {
    let answerFirst!: (value: typeof catalog) => void;
    const { api } = await setup({ catalog: vi.fn<QuestionApi['catalog']>()
      .mockImplementationOnce(() => new Promise(resolve => { answerFirst = resolve; })).mockRejectedValue(failure()) });
    const first = vi.mocked(api.catalog).mock.calls[0][0]!;
    controller.actions.setContext({ ...context(), creatorAccountId: 'synthetic-other' });
    expect(first.aborted).toBe(true);
    answerFirst(catalog);
    await vi.advanceTimersByTimeAsync(0);
    expect([reads(api), ...list()]).toEqual([2, null, null]);
  });

  it('goes with the account, and the next one starts anew', async () => {
    const { api } = await setup();
    expect(list()).toEqual([catalog, null]);
    vi.mocked(api.catalog).mockRejectedValue(failure());
    controller.actions.setContext({ ...context(), creatorAccountId: 'synthetic-other' });
    expect(list()).toEqual([null, null]);
    await vi.advanceTimersByTimeAsync(12_000);
    expect(list()).toEqual([null, 'repeats']);
    controller.actions.setContext({ ...context(), creatorAccountId: 'synthetic-third' });
    expect(list()).toEqual([null, null]);
  });

  it('isn’t asked for after the page is left', async () => {
    const { api } = await setup({ catalog: vi.fn<QuestionApi['catalog']>().mockRejectedValue(failure()) });
    controller.actions.dispose();
    await vi.advanceTimersByTimeAsync(120_000);
    expect(reads(api)).toBe(1);
  });

  it('repeats an unreadable catalog and stops on refusal', async () => {
    const { api } = await setup({ catalog: vi.fn<QuestionApi['catalog']>().mockRejectedValueOnce(new QuestionContractError())
      .mockRejectedValue(Object.assign(failure(), { status: 403 })) });
    expect(list()).toEqual([null, null]);
    await vi.advanceTimersByTimeAsync(120_000);
    expect([reads(api), ...list()]).toEqual([2, null, 'none']);
  });

  it('comes by itself when its store opens again after a failed read', async () => {
    const stop = startWith();
    const answers = [new Response('{}', { status: 500 }), Response.json(catalog)];
    const fetcher = vi.fn(async () => answers.shift()!);
    controller = createQuestionStore(createQuestionApi({ fetcher }));
    try {
      controller.actions.setContext(context());
      stop.push({ analytics: 'starting' });
      await vi.advanceTimersByTimeAsync(60_000);
      // The repeat waits for the store without asking and without its time limit.
      expect([fetcher.mock.calls.length, controller.getState().catalog]).toEqual([1, null]);
      stop.push();
      await vi.advanceTimersByTimeAsync(0);
      expect([fetcher.mock.calls.length, ...list()]).toEqual([2, catalog, null]);
    } finally { stop(); }
  });
});

describe('Question lifecycle', () => {
  it('loads a page and resolves the exact source and conversation', async () => {
    const { api } = await setup();
    await controller.actions.run(plan);
    expect(controller.getState().status).toBe('ready');
    await controller.actions.openSource(answer().page.rows[0].evidence[0]);
    expect(controller.getState().source?.location.conversation_id).toBe('synthetic-chat');
    expect(api.evidence).toHaveBeenCalledOnce();
    expect(controller.getState().source?.items).toHaveLength(2);
  });
  it.each(['account', 'revision', 'disconnect', 'dispose'])('handles late results after %s changes', async (change) => {
    let finish!: (value: QuestionResult) => void;
    let started!: () => void;
    const began = new Promise<void>((resolve) => { started = resolve; });
    await setup({ answer: async () => { started(); return new Promise((resolve) => { finish = resolve; }); } });
    const pending = controller.actions.run(plan);
    await began;
    if (change === 'dispose') controller.actions.dispose();
    else {
      const next = context();
      if (change === 'account') next.creatorAccountId = 'synthetic-other';
      if (change === 'revision') next.projection.canonical_revision = 8;
      if (change === 'disconnect') next.connection = 'disconnected' as typeof next.connection;
      controller.actions.setContext(next);
    }
    finish(answer()); await pending;
    if (change === 'revision') expect(controller.getState().result).toEqual(answer());
    else expect(controller.getState().result).toBeNull();
    expect(controller.getState().source).toBeNull();
  });
  it('keeps answers and opens newer history while more messages arrive', async () => {
    const { api } = await setup();
    const next = context();
    const projection = { ...next.projection, status: 'pending' as const, canonical_revision: 8 };
    controller.actions.setContext({ ...next, projection });
    await controller.actions.run(plan);
    expect(controller.getState().result).toEqual(answer());
    await controller.actions.openSource(answer().page.rows[0].evidence[0]);
    controller.actions.setContext({ ...next, viewRevision: 9, projection: { ...projection,
      canonical_revision: 9, projected_revision: 8, projected_at: new Date().toISOString() },
      coverage: { ...next.coverage, as_of: new Date().toISOString() } });
    await vi.advanceTimersByTimeAsync(0);
    expect(api.evidence).toHaveBeenCalledTimes(2);
    expect(controller.getState().source).toEqual(evidence());
    expect(controller.getState().result).toEqual(answer());
  });
  it('keeps an open thread in place when its reference passes a background check', async () => {
    const { api } = await setup();
    await controller.actions.run(plan);
    const result = controller.getState().result!;
    const ref = result.page.rows[0].evidence[0];
    await controller.actions.openSource(ref);
    const next = context();
    controller.actions.setContext({ ...next, projection: { ...next.projection, canonical_revision: 8 } });
    expect(controller.getState()).toMatchObject({ source: evidence(), sourceLoading: false });
    expect(controller.getState().result).toBe(result);
    await vi.advanceTimersByTimeAsync(0);
    expect(api.evidence).toHaveBeenLastCalledWith(ref, expect.any(AbortSignal));
    expect(controller.getState().source).toEqual(evidence());
  });

  it('holds the shown answer through a reconnect and keeps its original expiry', async () => {
    const { api } = await setup();
    const next = context();
    const session = { connection_id: 'first', binding: 'run', bridge_session_id: 'session', creator_account_id: next.creatorAccountId,
      negotiated_protocol_version: '2' as const, server_version: 'synthetic' };
    controller.actions.setContext({ ...next, session });
    await vi.advanceTimersByTimeAsync(0);
    await controller.actions.run(plan);
    const shown = controller.getState().result;
    expect(shown).toBeTruthy();
    await vi.advanceTimersByTimeAsync(10 * 60_000);
    for (const connection of ['disconnected', 'reconnecting', 'connecting'] as const) {
      controller.actions.setContext({ ...next, session, connection, readModelState: 'degraded' });
      expect(controller.getState().message).toBeNull();
      expect(controller.getState().canRun).toBe(false);
      expect(controller.getState().result).toBe(shown);
      await controller.actions.run(plan);
    }
    const restored = { ...next, session: { ...session, connection_id: 'second' } };
    controller.actions.setContext({ ...restored, readModelState: 'loading' });
    expect(controller.getState().canRun).toBe(false);
    expect(controller.getState().result).toBe(shown);
    controller.actions.setContext(restored);
    expect(controller.getState().result).toBe(shown);
    expect(controller.getState().message).toBeNull();
    expect(controller.getState().canRun).toBe(true);
    expect(api.answer).toHaveBeenCalledOnce();
    await vi.advanceTimersByTimeAsync(5 * 60_000);
    expect(api.answer).toHaveBeenCalledTimes(2);
    expect(controller.getState().message).toBeNull();
  });
  it('clears the held answer when a different session connects', async () => {
    await setup();
    const next = context();
    const session = { connection_id: 'first', binding: 'run', bridge_session_id: 'session', creator_account_id: next.creatorAccountId,
      negotiated_protocol_version: '2' as const, server_version: 'synthetic' };
    controller.actions.setContext({ ...next, session });
    await vi.advanceTimersByTimeAsync(0);
    await controller.actions.run(plan);
    controller.actions.setContext({ ...next, connection: 'disconnected', session });
    expect(controller.getState().result).toBeTruthy();
    controller.actions.setContext({ ...next, session: { ...session, bridge_session_id: 'other' } });
    expect(controller.getState().result).toBeNull();
  });
  it('waits for the first finished result', async () => {
    const { api } = await setup();
    const next = context();
    controller.actions.setContext({ ...next, creatorAccountId: 'other', projection: { ...next.projection,
      status: 'pending', projected_revision: 0, projected_at: null } });
    expect(controller.getState().message).toBe('Questions open when your first results are ready.');
    await controller.actions.run(plan);
    expect(api.answer).not.toHaveBeenCalled();
    controller.actions.setContext({ ...next, creatorAccountId: 'other', projection: { ...next.projection,
      status: 'pending', canonical_revision: 8 } });
    expect(controller.getState().canRun).toBe(true);
  });
  it('does not show a first page for another account', async () => {
    await setup({ answer: async () => { const value = answer(); value.question.account_ref = `a1:${'9'.repeat(64)}`; return value; } });
    await controller.actions.run(plan);
    expect(controller.getState().status).toBe('running'); expect(controller.getState().result).toBeNull();
  });
  it('expires displayed source text before renewing the answer', async () => {
    await setup(); await controller.actions.run(plan);
    await controller.actions.openSource(answer().page.rows[0].evidence[0]);
    await vi.advanceTimersByTimeAsync(15 * 60_000);
    expect(controller.getState().source).toBeNull(); expect(controller.getState().status).toBe('ready');
  });
  it('replaces an expired cursor and returns to the chosen page with the original cutoff', async () => {
    let cursor = 'old';
    const read = vi.fn<QuestionApi['answer']>(async request => {
      if (request.cursor === 'old') {
        cursor = 'new';
        throw Object.assign(new QuestionApiError('stale', 'Expired'), { status: 404 });
      }
      const result = answer(request, request.cursor ? 2 : 1);
      result.next_cursor = request.cursor ? null : cursor;
      result.page.has_more = !request.cursor;
      result.page.total_matching_conversations = 2;
      return result;
    });
    await setup({ answer: read });
    await controller.actions.run(plan);
    await controller.actions.next();
    await vi.advanceTimersByTimeAsync(1999);
    expect(read).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(1);
    expect(read.mock.calls.map(([p]) => p.cursor)).toEqual([undefined, 'old', undefined, 'new']);
    expect(read.mock.calls.every(([p]) => p.cutoff === plan.cutoff)).toBe(true);
    expect(controller.getState()).toMatchObject({ pageNumber: 2, status: 'ready' });
  });
  it('rejects a changed row identity on the next page', async () => {
    await setup({ answer: async (p) => {
      const value = answer(p, p.cursor ? 2 : 1);
      value.next_cursor = p.cursor ? null : 'synthetic-next';
      value.page.has_more = !p.cursor; value.page.total_matching_conversations = 2;
      value.question.snapshot.source_snapshot_digest = `sha256:${(p.cursor ? '2' : '1').repeat(64)}`;
      return value;
    } });
    await controller.actions.run(plan);
    expect(controller.getState().result?.page.rows).toHaveLength(1);
    await controller.actions.next();
    expect(controller.getState().result).toBeNull(); expect(controller.getState().status).toBe('running');
  });
  it('keeps disabled pricing out of requests', async () => {
    const { api } = await setup();
    await controller.actions.run({ ...plan, question: 'pricing_discussions.v1' });
    expect(api.answer).not.toHaveBeenCalled();
  });
  it('does not open a source that was not returned in the current page', async () => {
    const { api } = await setup(); await controller.actions.run(plan);
    await controller.actions.openSource(answer(plan, 2).page.rows[0].evidence[0]);
    expect(api.evidence).not.toHaveBeenCalled();
  });

});

it('pages backward without mixing rows and without extending result expiry', async () => {
  await setup({ answer: async (p) => {
    const value = answer(p, p.cursor ? 2 : 1);
    value.next_cursor = p.cursor ? null : 'synthetic-next';
    value.page.has_more = !p.cursor; value.page.total_matching_conversations = 2;
    return value;
  } });
  await controller.actions.run(plan);
  const first = controller.getState().result?.page.rows[0].conversation_ref;
  await vi.advanceTimersByTimeAsync(10 * 60_000);
  await controller.actions.next();
  expect(controller.getState().pageNumber).toBe(2);
  expect(controller.getState().result?.page.rows).toHaveLength(1);
  expect(controller.getState().result?.page.rows[0].conversation_ref).not.toBe(first);
  await controller.actions.previous();
  expect(controller.getState().pageNumber).toBe(1);
  expect(controller.getState().result?.page.rows[0].conversation_ref).toBe(first);
  await vi.advanceTimersByTimeAsync(5 * 60_000);
    expect(controller.getState().status).toBe('ready');
    expect(controller.getState().pageNumber).toBe(1);
});

it('clears a refused quote and history without clearing the answer on revision change', async () => {
  let removed = false;
  const { api } = await setup({ evidence: vi.fn(async () => {
    if (removed) throw new Error('unavailable');
    return evidence();
  }) });
  await controller.actions.run(plan);
  const ref = answer().page.rows[0].evidence[0];
  await controller.actions.openSource(ref);
  expect(Boolean(controller.getState().source?.items.length)).toBe(true);
  removed = true;
  const next = context();
  controller.actions.setContext({ ...next, viewRevision: 8, projection: { ...next.projection, canonical_revision: 8, status: 'pending' } });
  await vi.advanceTimersByTimeAsync(100);
  await expect(api.evidence(ref, new AbortController().signal)).rejects.toThrow('unavailable');
  expect(controller.getState()).toMatchObject({ source: null });
  expect(controller.getState().result).toBeTruthy();
});

it('drops a late quote response from the previous revision', async () => {
  let finish!: (value: ReturnType<typeof evidence>) => void;
  await setup({ evidence: () => new Promise(resolve => { finish = resolve; }) });
  await controller.actions.run(plan);
  const pending = controller.actions.openSource(answer().page.rows[0].evidence[0]);
  const next = context();
  controller.actions.setContext({ ...next, viewRevision: 8, projection: { ...next.projection, canonical_revision: 8 } });
  finish(evidence());
  await pending;
  expect(Boolean(controller.getState().source?.items[0].text)).toBe(false);
});

it('keeps the shorter source deadline across reconnects', async () => {
  const page = answer();
  page.question.snapshot.retention_due_at = new Date(Date.now() + 60_000).toISOString();
  await setup({ answer: async () => page });
  await controller.actions.run(plan);
  await controller.actions.openSource(page.page.rows[0].evidence[0]);
  await vi.advanceTimersByTimeAsync(30_000);
  controller.actions.setContext({ ...context(), connection: 'disconnected', session: null });
  controller.actions.setContext(context());
  await vi.advanceTimersByTimeAsync(30_000);
  expect(controller.getState()).toMatchObject({ result: null, source: null });
});

it('hides a revoked source when the same session reconnects to a later revision', async () => {
  await setup();
  const next = context();
  const session = { connection_id: 'first', bridge_session_id: 'session', creator_account_id: next.creatorAccountId,
    negotiated_protocol_version: '2' as const, server_version: 'synthetic' };
  controller.actions.setContext({ ...next, session });
  await vi.advanceTimersByTimeAsync(0);
  await controller.actions.run(plan);
  await controller.actions.openSource(answer().page.rows[0].evidence[0]);
  expect(controller.getState().source).toBeTruthy();
  controller.actions.setContext({ ...next, connection: 'disconnected', session: null });
  controller.actions.setContext({ ...next, session: { ...session, connection_id: 'second' },
    viewRevision: 8, projection: { ...next.projection, canonical_revision: 8 } });
  expect(controller.getState().source).toBeNull();
});

describe('source rechecks', () => {
  function revision(value: number) {
    const next = context();
    return { ...next, viewRevision: value, projection: { ...next.projection, canonical_revision: value } };
  }

  async function shown() {
    const { api } = await setup();
    await controller.actions.run(plan);
    const ref = answer().page.rows[0].evidence[0];
    await controller.actions.openSource(ref);
    const check = vi.mocked(api.evidence);
    check.mockClear();
    const pending: Array<{ pass: () => void; refuse: () => void; signal?: AbortSignal }> = [];
    check.mockImplementation((_ref, signal) => new Promise((resolve, reject) => {
      pending.push({ pass: () => resolve(evidence()), refuse: () => reject(new Error('unavailable')), signal });
    }));
    return { ...controller.getState(), check, pending, ref };
  }

  it('keeps the quote and history through twenty revisions with only one follow-up', async () => {
    const initial = await shown();
    const visible = () => controller.getState().source?.reference.message_ref === initial.ref.message_ref && !controller.getState().sourceLoading;
    const changes: boolean[] = [];
    const stop = controller.subscribe(() => changes.push(visible()));
    for (let i = 8; i <= 27; i++) {
      controller.actions.setContext(revision(i));
      await vi.advanceTimersByTimeAsync(0);
      expect(visible()).toBe(true);
    }
    expect(initial.check).toHaveBeenCalledOnce();
    expect(initial.pending[0].signal?.aborted).toBe(false);
    initial.pending[0].pass();
    await vi.advanceTimersByTimeAsync(0);
    expect(initial.check).toHaveBeenCalledTimes(2);
    controller.actions.setContext(revision(27));
    initial.pending[1].pass();
    await vi.advanceTimersByTimeAsync(0);
    controller.actions.setContext(revision(27));
    expect(initial.check).toHaveBeenCalledTimes(2);
    for (const [ref] of initial.check.mock.calls) expect(ref).toEqual(initial.ref);
    stop();
    expect(changes).not.toContain(false);
    expect(visible()).toBe(true);
    expect(controller.getState().result).toBe(initial.result);
  });

  it('clears the text on refusal even with another revision due and preserves the deadline', async () => {
    const initial = await shown();
    await vi.advanceTimersByTimeAsync(14 * 60_000);
    controller.actions.setContext(revision(8));
    await vi.advanceTimersByTimeAsync(0);
    controller.actions.setContext(revision(9));
    expect(controller.getState().source).toBe(initial.source);
    initial.pending[0].refuse();
    await vi.advanceTimersByTimeAsync(0);
    expect(controller.getState()).toMatchObject({
      source: null, sourceLoading: true, sourceFailure: null,
    });
    expect(controller.getState().result).toBe(initial.result);
    expect(initial.check).toHaveBeenCalledOnce();
    await vi.advanceTimersByTimeAsync(60_000);
    expect(controller.getState().result).toBeTruthy();
    expect(controller.getState().sourceFailure).toBeNull();
  });

  it.each(['gap', 'resync', 'reconnect'] as const)('hides both texts immediately on %s and requires a fresh check', async event => {
    const initial = await shown();
    controller.actions.setContext(revision(8));
    await vi.advanceTimersByTimeAsync(0);
    expect(controller.getState().source).toBe(initial.source);
    if (event === 'resync') controller.actions.setContext({ ...revision(8), readModelState: 'resyncing' });
    if (event === 'reconnect') controller.actions.setContext({ ...revision(8), connection: 'disconnected', session: null });
    if (event === 'gap') controller.actions.setContext(revision(10));
    expect(controller.getState()).toMatchObject({ source: null, sourceLoading: true });
    expect(initial.pending[0].signal?.aborted).toBe(true);
    if (event !== 'gap') controller.actions.setContext(revision(9));
    initial.pending[0].pass();
    await vi.advanceTimersByTimeAsync(0);
    expect(controller.getState().source).toBeNull();
    expect(initial.check).toHaveBeenCalledTimes(2);
    initial.pending[1].pass();
    await vi.advanceTimersByTimeAsync(0);
    expect(controller.getState()).toMatchObject({ source: evidence() });
    expect(controller.getState().result).toBe(initial.result);
  });

  it.each(['close', 'account', 'session', 'expiry'] as const)('drops pending work on %s without reopening', async event => {
    const initial = await shown();
    controller.actions.setContext(revision(8));
    await vi.advanceTimersByTimeAsync(0);
    controller.actions.setContext(revision(9));
    if (event === 'close') controller.actions.closeSource();
    if (event === 'account') controller.actions.setContext({ ...revision(9), creatorAccountId: 'other' });
    if (event === 'session') controller.actions.setContext({ ...revision(9), session: {
      bridge_session_id: 'changed', connection_id: 'new', creator_account_id: context().creatorAccountId,
      negotiated_protocol_version: '2', server_version: 'synthetic',
    } });
    if (event === 'expiry') await vi.advanceTimersByTimeAsync(15 * 60_000);
    expect(controller.getState()).toMatchObject({ source: null, sourceLoading: false });
    expect(initial.pending[0].signal?.aborted).toBe(true);
    initial.pending[0].pass();
    await vi.advanceTimersByTimeAsync(0);
    const attempts = initial.check.mock.calls.length;
    expect(attempts).toBeGreaterThan(0);
    await vi.advanceTimersByTimeAsync(30_000);
    expect(initial.check).toHaveBeenCalledTimes(attempts);
    expect(controller.getState().source).toBeNull();
    if (event === 'expiry') expect(controller.getState().status).toBe('ready');
    else expect(controller.getState().result).toBe(event === 'close' ? initial.result : null);
  });

  it('only displays a late first quote after the newer check succeeds', async () => {
    const replies: Array<() => void> = [];
    await setup({ evidence: () => new Promise(resolve => { replies.push(() => resolve(evidence())); }) });
    await controller.actions.run(plan);
    const pending = controller.actions.openSource(answer().page.rows[0].evidence[0]);
    controller.actions.setContext(revision(8));
    replies[0]();
    await pending;
    await vi.advanceTimersByTimeAsync(0);
    expect(controller.getState().source).toBeNull();
    expect(replies).toHaveLength(2);
    replies[1]();
    await vi.advanceTimersByTimeAsync(0);
    expect(controller.getState().source).toEqual(evidence());
  });
});

it('keeps a quote when the metrics change without rerunning the pinned question', async () => {
  const { api } = await setup();
  const next = { ...context(), publications: { metrics: 'one', findings: 'one' } };
  controller.actions.setContext(next);
  await controller.actions.run(plan);
  await controller.actions.openSource(answer().page.rows[0].evidence[0]);
  const result = controller.getState().result;
  controller.actions.setContext({ ...next, publications: { metrics: 'one', findings: 'two' } });
  expect(controller.getState().source).toBeTruthy();
  controller.actions.setContext({ ...next, publications: { metrics: 'two', findings: 'two' } });
  expect(controller.getState().source).toEqual(evidence());
  expect(controller.getState().result).toBe(result);
  expect(api.answer).toHaveBeenCalledOnce();
  expect(api.evidence).toHaveBeenCalledOnce();
});

it.each([false, true])('removes a question, card and late response before the next answer, after a removal that is over: %s', async over => {
  vi.stubGlobal('fetch', vi.fn(() => new Promise(() => {})));
  const stop = startReadiness(vi.fn(), 'scope');
  const publish = (analytics: 'ready' | 'starting', removals = 0) =>
    acceptReadiness({ binding: 'scope', inbox: 'ready', findings: analytics, analytics, removals });
  publish('ready');
  try {
    const { api } = await setup();
    await controller.actions.run(plan);
    await controller.actions.openSource(evidence().reference);
    expect(controller.getState().source).toBeTruthy();
    const pending = Promise.withResolvers<ReturnType<typeof evidence>>();
    vi.mocked(api.evidence).mockReturnValueOnce(pending.promise);
    const late = controller.actions.openSource(evidence().reference);
    await Promise.resolve();
    publish(over ? 'ready' : 'starting', Number(over));
    const empty = { result: null, source: null, sourceFailure: null };
    expect(controller.getState()).toMatchObject(empty);
    pending.resolve(evidence());
    await late;
    expect(controller.getState()).toMatchObject(over ? { source: null } : empty);
    publish('ready', Number(over));
    await vi.waitFor(() => expect(controller.getState().source).toEqual(evidence()));
    expect(api.answer).toHaveBeenCalledTimes(2);
    expect(controller.getState().result).toEqual(answer());
  } finally { stop(); }
});

it.each([0, 1])('takes an answer and its quote away with the first state after a lost connection only when it tells of a removal: %i', async removals => {
  const stop = startWith({ removals: 0 });
  try {
    await setup();
    const next = context();
    const session = { connection_id: 'first', binding: 'scope', bridge_session_id: 'session', creator_account_id: next.creatorAccountId,
      negotiated_protocol_version: '2' as const, server_version: 'synthetic' };
    controller.actions.setContext({ ...next, session });
    await vi.advanceTimersByTimeAsync(0);
    await controller.actions.run(plan);
    await controller.actions.openSource(evidence().reference);
    const { result, source } = controller.getState();
    expect(result && source).toBeTruthy();
    connectionLost();
    controller.actions.setContext({ ...next, session, connection: 'reconnecting', readModelState: 'degraded' });
    expect(controller.getState()).toMatchObject({ result, source });
    stop.push({ removals });
    expect(controller.getState()).toMatchObject(removals ? { result: null, source: null } : { result, source });
  } finally { stop(); }
});

it('uses new cursors for a renewed question without widening the time range', async () => {
  vi.stubGlobal('fetch', vi.fn(() => new Promise(() => {})));
  const stop = startReadiness(vi.fn(), 'scope');
  const ready = (metrics: string) => acceptReadiness({ binding: 'scope', inbox: 'ready', findings: 'ready', analytics: 'ready' },
    { metrics, findings: 'same' });
  ready('first');
  try {
    let token = 'old';
    const answerPage = vi.fn<QuestionApi['answer']>(async request => {
      const value = answer(request, request.cursor ? 2 : 1);
      value.next_cursor = request.cursor ? null : token;
      value.page.has_more = !request.cursor;
      value.page.total_matching_conversations = 2;
      return value;
    });
    await setup({ answer: answerPage });
    await controller.actions.run(plan);
    await controller.actions.next();
    token = 'new';
    await vi.advanceTimersByTimeAsync(60_000);
    const returned = new Promise<void>(resolve => {
      const off = controller.subscribe(state => { if (state.result) { off(); resolve(); } });
    });
    acceptReadiness({ binding: 'scope', inbox: 'ready', findings: 'starting', analytics: 'starting' });
    ready('second');
    expect(controller.getState().result).toBeNull();
    await returned;
    expect(controller.getState().pageNumber).toBe(2);
    expect(answerPage.mock.calls.map(([p]) => p.cursor)).toEqual([undefined, 'old', undefined, 'new']);
    expect(answerPage.mock.calls.every(([p]) => p.cutoff === plan.cutoff)).toBe(true);
    await vi.advanceTimersByTimeAsync(14 * 60_000);
    expect(controller.getState().status).toBe('ready');
    expect(answerPage.mock.calls.length).toBeGreaterThan(4);
  } finally { controller.actions.dispose(); stop(); }
});
