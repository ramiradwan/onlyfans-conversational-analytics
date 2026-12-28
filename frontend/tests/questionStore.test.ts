import { webcrypto } from 'node:crypto';

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { startWith } from './programFixture';
import type { QuestionResult } from '../src/analytics/questionContract';
import { acceptReadiness, connectionLost, startReadiness } from '../src/services/startupReadiness';
import type { QuestionApi } from '../src/services/questionApi';
import { createQuestionStore, type QuestionStore } from '../src/store/questionStore';
import { answer, catalog, context, evidence, NOW, plan, thread } from './questionFixture';

let controller: QuestionStore;
beforeEach(() => { vi.stubGlobal('crypto', webcrypto); vi.useFakeTimers(); vi.setSystemTime(NOW); });
afterEach(() => { controller?.actions.dispose(); vi.useRealTimers(); vi.unstubAllGlobals(); });
async function setup(overrides: Partial<QuestionApi> = {}) {
  const api: QuestionApi = { catalog: vi.fn(async () => catalog), answer: vi.fn(async (p) => answer(p)),
    evidence: vi.fn(async () => evidence()), clear: vi.fn(async () => undefined), ...overrides };
  const getPage = vi.fn(async () => thread());
  controller = createQuestionStore(api, { getPage });
  controller.actions.setContext(context());
  await Promise.resolve();
  return { api, getPage };
}
describe('Question lifecycle', () => {
  it('loads a page and resolves the exact source and conversation', async () => {
    const { getPage } = await setup();
    await controller.actions.run(plan);
    expect(controller.getState().status).toBe('ready');
    await controller.actions.openSource(answer().page.rows[0].evidence[0]);
    expect(controller.getState().source?.location.conversation_id).toBe('synthetic-chat');
    await controller.actions.openConversation();
    expect(getPage).toHaveBeenCalledOnce(); expect(controller.getState().thread?.items).toHaveLength(1);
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
    const { getPage } = await setup();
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
    const newer = thread();
    newer.projection.canonical_revision = 9;
    newer.projection.projected_revision = 8;
    getPage.mockResolvedValue(newer);
    await controller.actions.openConversation();
    expect(controller.getState().thread).toEqual(newer);
    expect(controller.getState().result).toEqual(answer());
  });
  it('keeps an open thread in place when its reference passes a background check', async () => {
    const { api, getPage } = await setup();
    await controller.actions.run(plan);
    const result = controller.getState().result!;
    const ref = result.page.rows[0].evidence[0];
    await controller.actions.openSource(ref);
    await controller.actions.openConversation();
    const next = context();
    controller.actions.setContext({ ...next, projection: { ...next.projection, canonical_revision: 8 } });
    expect(controller.getState()).toMatchObject({ source: evidence(), thread: thread(), sourceLoading: false });
    expect(controller.getState().result).toBe(result);
    await vi.advanceTimersByTimeAsync(0);
    expect(api.evidence).toHaveBeenLastCalledWith(ref, expect.any(AbortSignal));
    expect(getPage).toHaveBeenCalledOnce();
    expect(controller.getState().thread).toEqual(thread());
  });

  it('discards late history and rechecks the new revision before displaying it', async () => {
    const { api, getPage } = await setup();
    await controller.actions.run(plan);
    await controller.actions.openSource(answer().page.rows[0].evidence[0]);
    let finish!: (value: ReturnType<typeof thread>) => void;
    getPage.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
    const pending = controller.actions.openConversation();
    await vi.advanceTimersByTimeAsync(0);
    const signal = vi.mocked(api.evidence).mock.calls.at(-1)![1]!;
    vi.mocked(api.evidence).mockRejectedValue(new Error('unavailable'));
    const next = context();
    controller.actions.setContext({ ...next, projection: { ...next.projection, canonical_revision: 8 } });
    expect(signal.aborted).toBe(false);
    finish(thread());
    await pending;
    await vi.advanceTimersByTimeAsync(0);
    expect(controller.getState()).toMatchObject({ source: null, thread: null });
    expect(controller.getState().result).toBeTruthy();
    await vi.advanceTimersByTimeAsync(15 * 60_000);
    expect(controller.getState().result).toBeNull();
  });

  it('holds the shown answer through a reconnect and keeps its original expiry', async () => {
    const { api } = await setup();
    const next = context();
    const session = { connection_id: 'first', binding: 'run', bridge_session_id: 'session', creator_account_id: next.creatorAccountId,
      negotiated_protocol_version: '2' as const, server_version: 'synthetic' };
    controller.actions.setContext({ ...next, session });
    await Promise.resolve();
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
    expect(controller.getState().result).toBeNull();
    expect(controller.getState().message).toBe('These results expired. Run the question again.');
  });
  it('clears the held answer when a different session connects', async () => {
    await setup();
    const next = context();
    const session = { connection_id: 'first', binding: 'run', bridge_session_id: 'session', creator_account_id: next.creatorAccountId,
      negotiated_protocol_version: '2' as const, server_version: 'synthetic' };
    controller.actions.setContext({ ...next, session });
    await Promise.resolve();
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
    expect(controller.getState().status).toBe('error'); expect(controller.getState().result).toBeNull();
  });
  it('expires displayed source text without another request', async () => {
    await setup(); await controller.actions.run(plan);
    await controller.actions.openSource(answer().page.rows[0].evidence[0]);
    await vi.advanceTimersByTimeAsync(15 * 60_000);
    expect(controller.getState().source).toBeNull(); expect(controller.getState().status).toBe('stale');
  });
  it.each(['generation', 'row identity'])('rejects a changed %s on the next page', async (identity) => {
    await setup({ answer: async (p) => {
      const value = answer(p, p.cursor ? 2 : 1);
      value.next_cursor = p.cursor ? null : 'synthetic-next';
      value.page.has_more = !p.cursor; value.page.total_matching_conversations = 2;
      const snapshot = value.question.snapshot;
      if (identity === 'row identity') {
        const { account_ref, source_revision, source_message_count, retention_due_at } = snapshot;
        value.question.snapshot = { account_ref, source_revision, source_message_count, retention_due_at,
          source_snapshot_digest: `sha256:${(p.cursor ? '2' : '1').repeat(64)}` };
      } else if (p.cursor && 'projection_generation' in snapshot) {
        snapshot.projection_generation = 3;
      }
      return value;
    } });
    await controller.actions.run(plan);
    expect(controller.getState().result?.page.rows).toHaveLength(1);
    await controller.actions.next();
    expect(controller.getState().result).toBeNull(); expect(controller.getState().status).toBe('error');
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
  it('refuses conversation history from another account', async () => {
    const { getPage } = await setup(); await controller.actions.run(plan);
    await controller.actions.openSource(answer().page.rows[0].evidence[0]);
    getPage.mockResolvedValue({ ...thread(), creator_account_id: 'synthetic-other' });
    await controller.actions.openConversation();
    expect(controller.getState().thread).toBeNull(); expect(controller.getState().source).toBeNull();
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
  expect(controller.getState().result).toBeNull();
  expect(controller.getState().status).toBe('stale');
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
  await controller.actions.openConversation();
  expect(Boolean(controller.getState().source?.text && controller.getState().thread)).toBe(true);
  removed = true;
  const next = context();
  controller.actions.setContext({ ...next, viewRevision: 8, projection: { ...next.projection, canonical_revision: 8, status: 'pending' } });
  await vi.advanceTimersByTimeAsync(100);
  await expect(api.evidence(ref, new AbortController().signal)).rejects.toThrow('unavailable');
  expect(controller.getState()).toMatchObject({ source: null, thread: null });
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
  expect(Boolean(controller.getState().source?.text)).toBe(false);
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
  await Promise.resolve();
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
    const { api, getPage } = await setup();
    await controller.actions.run(plan);
    const ref = answer().page.rows[0].evidence[0];
    await controller.actions.openSource(ref);
    await controller.actions.openConversation();
    const check = vi.mocked(api.evidence);
    check.mockClear();
    const pending: Array<{ pass: () => void; refuse: () => void; signal?: AbortSignal }> = [];
    check.mockImplementation((_ref, signal) => new Promise((resolve, reject) => {
      pending.push({ pass: () => resolve(evidence()), refuse: () => reject(new Error('unavailable')), signal });
    }));
    return { ...controller.getState(), check, pending, ref, getPage };
  }

  it('keeps the quote and history through twenty revisions with only one follow-up', async () => {
    const initial = await shown();
    const visible = () => controller.getState().source === initial.source
      && controller.getState().thread === initial.thread && !controller.getState().sourceLoading;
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
    expect(initial.getPage).toHaveBeenCalledOnce();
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
    expect(controller.getState().thread).toBe(initial.thread);
    initial.pending[0].refuse();
    await vi.advanceTimersByTimeAsync(0);
    expect(controller.getState()).toMatchObject({
      source: null, thread: null, sourceLoading: false, sourceError: 'We couldn’t open this quote.',
    });
    expect(controller.getState().result).toBe(initial.result);
    expect(initial.check).toHaveBeenCalledOnce();
    await vi.advanceTimersByTimeAsync(60_000);
    expect(controller.getState().result).toBeNull();
    expect(controller.getState().sourceError).toBeNull();
  });

  it.each(['gap', 'resync', 'reconnect'] as const)('hides both texts immediately on %s and requires a fresh check', async event => {
    const initial = await shown();
    controller.actions.setContext(revision(8));
    await vi.advanceTimersByTimeAsync(0);
    expect(controller.getState().source).toBe(initial.source);
    if (event === 'resync') controller.actions.setContext({ ...revision(8), readModelState: 'resyncing' });
    if (event === 'reconnect') controller.actions.setContext({ ...revision(8), connection: 'disconnected', session: null });
    if (event === 'gap') controller.actions.setContext(revision(10));
    expect(controller.getState()).toMatchObject({ source: null, thread: null, sourceLoading: true });
    expect(initial.pending[0].signal?.aborted).toBe(true);
    if (event !== 'gap') controller.actions.setContext(revision(9));
    initial.pending[0].pass();
    await vi.advanceTimersByTimeAsync(0);
    expect(controller.getState().source).toBeNull();
    expect(controller.getState().thread).toBeNull();
    expect(initial.check).toHaveBeenCalledTimes(2);
    initial.pending[1].pass();
    await vi.advanceTimersByTimeAsync(0);
    expect(controller.getState()).toMatchObject({ source: evidence(), thread: thread() });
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
    expect(controller.getState()).toMatchObject({ source: null, thread: null, sourceLoading: false });
    expect(initial.pending[0].signal?.aborted).toBe(true);
    initial.pending[0].pass();
    await vi.advanceTimersByTimeAsync(0);
    expect(initial.check).toHaveBeenCalledOnce();
    expect(controller.getState().source).toBeNull();
    expect(controller.getState().result).toBe(event === 'close' ? initial.result : null);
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

it.each([false, true])('removes a question, quote, thread and late history before the next answer, after a removal that is over: %s', async over => {
  vi.stubGlobal('fetch', vi.fn(() => new Promise(() => {})));
  const stop = startReadiness(vi.fn(), 'scope');
  const publish = (analytics: 'ready' | 'starting', removals = 0) =>
    acceptReadiness({ binding: 'scope', inbox: 'ready', findings: analytics, analytics, removals });
  publish('ready');
  try {
    const { api, getPage } = await setup();
    await controller.actions.run(plan);
    await controller.actions.openSource(evidence().reference);
    await controller.actions.openConversation();
    expect(controller.getState().thread).toBeTruthy();
    const pending = Promise.withResolvers<ReturnType<typeof thread>>();
    getPage.mockReturnValueOnce(pending.promise);
    const late = controller.actions.openConversation();
    await Promise.resolve();
    publish(over ? 'ready' : 'starting', Number(over));
    const empty = { result: null, source: null, thread: null, retrySource: undefined };
    expect(controller.getState()).toMatchObject(empty);
    pending.resolve(thread());
    await late;
    expect(controller.getState()).toMatchObject(over ? { thread: null } : empty);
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
    await Promise.resolve();
    await controller.actions.run(plan);
    await controller.actions.openSource(evidence().reference);
    const { result, source } = controller.getState();
    expect(result && source).toBeTruthy();
    connectionLost();
    controller.actions.setContext({ ...next, session, connection: 'reconnecting', readModelState: 'degraded' });
    expect(controller.getState()).toMatchObject({ result, source });
    stop.push({ removals });
    expect(controller.getState()).toMatchObject(removals ? { result: null, source: null, thread: null } : { result, source });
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
    expect(controller.getState().status).toBe('stale');
  } finally { controller.actions.dispose(); stop(); }
});
