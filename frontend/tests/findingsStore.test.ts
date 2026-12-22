import { webcrypto } from 'node:crypto';

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { FindingsClientError, type FindingsClient } from '../src/analytics/findingsClient';
import { parseFindings, type FindingsResponse } from '../src/analytics/findingsContract';
import type { SourceEvidence } from '../src/analytics/questionContract';
import { QuestionApiError } from '../src/services/questionApi';
import { createFindingsPresentation, createFindingsStore, type FindingsStore } from '../src/store/findingsStore';
import { expectedAccountRef } from '../src/analytics/questionContract';
import { findingsBaselineFixture as baseline, findingsResponse, findingsFilteredResponse, findingsSource, findingsSubsetResponse } from '../src/story-only/findingsFixtures';
import { context, limitedQuestions } from './questionFixture';

let store: FindingsStore;
beforeEach(() => vi.stubGlobal('crypto', webcrypto));
afterEach(() => { store?.actions.dispose(); vi.unstubAllGlobals(); });
function setup(overrides: Partial<FindingsClient> = {}, presentation?: ReturnType<typeof createFindingsPresentation>) {
  const api: FindingsClient = { context: vi.fn(async () => { throw new Error('Unavailable'); }), read: vi.fn(async (request) => parseFindings(request.category_filter ? findingsFilteredResponse(request) : findingsResponse(request), request)),
    evidence: vi.fn(async (reference) => findingsSource(reference)), ...overrides };
  store = createFindingsStore(api, { presentation }); store.actions.setContext(baseline, context(), 'all');
  return api;
}
const ready = async () => vi.waitFor(() => expect(store.getState().status).toBe('ready'));

describe('findings store', () => {
  it('reveals once across scope changes, temporary invalidation and a remount', async () => {
    const presentation = createFindingsPresentation();
    const api = setup({}, presentation);
    await ready();
    expect(store.getState().firstInsight).toBe(true);

    const dates = { ...baseline, requested_window: { ...baseline.requested_window, end: '2026-09-20T23:59:59.999Z' } };
    const category = { task: 'message_topics' as const, category_id: 'synthetic-topic' };
    store.actions.setContext(dates, context(), 'all');
    await ready();
    expect(store.getState().firstInsight).toBe(false);
    store.actions.setContext(dates, context(), 'inbound');
    await ready();
    expect(store.getState().firstInsight).toBe(false);
    store.actions.setContext(dates, context(), 'inbound', category);
    await ready();
    expect(store.getState().firstInsight).toBe(false);

    store.actions.setContext(null, { ...context(), readModelState: 'loading' }, 'inbound', category);
    expect(store.getState().result).toBeNull();
    expect(store.getState().established).toBe(true);
    store.actions.setContext(dates, context(), 'inbound', category);
    await ready();
    expect(store.getState().firstInsight).toBe(false);

    store.actions.dispose();
    store = createFindingsStore(api, { presentation });
    store.actions.setContext(baseline, context(), 'all');
    await ready();
    expect(store.getState().firstInsight).toBe(false);
  });

  it('rearms for a new session, a new account or a new presentation', async () => {
    const api = setup({ read: async request => {
      const result = findingsResponse(request);
      result.evidence_page.items = result.evidence_page.items.map(item => ({
        ...item, reference: { ...item.reference, account_ref: request.baseline.account_ref },
      }));
      return parseFindings(result, request);
    } });
    await ready();
    expect(store.getState().firstInsight).toBe(true);
    const owner = context();
    const session = { connection_id: 'synthetic-connection', bridge_session_id: 'synthetic-session',
      creator_account_id: owner.creatorAccountId!, negotiated_protocol_version: '2' as const, server_version: 'synthetic' };
    store.actions.setContext(baseline, { ...owner, session }, 'all');
    await ready();
    expect(store.getState().firstInsight).toBe(true);
    store.actions.setContext(null, { ...owner, connection: 'disconnected', readModelState: 'degraded' }, 'all');
    expect(store.getState().result).toBeNull();
    store.actions.setContext(baseline, { ...owner, session: { ...session, connection_id: 'synthetic-reconnection' } }, 'all');
    await ready();
    expect(store.getState().firstInsight).toBe(false);

    const nextSession = { ...session, bridge_session_id: 'another-synthetic-session' };
    store.actions.setContext(baseline, { ...owner, session: nextSession }, 'all');
    await ready();
    expect(store.getState().firstInsight).toBe(true);

    const creatorAccountId = 'another-synthetic-account';
    const next = { ...baseline, account_ref: await expectedAccountRef(creatorAccountId) };
    store.actions.setContext(next, { ...owner, creatorAccountId, session: { ...nextSession, creator_account_id: creatorAccountId } }, 'all');
    await ready();
    expect(store.getState().firstInsight).toBe(true);

    store.actions.dispose();
    store = createFindingsStore(api);
    store.actions.setContext(baseline, owner, 'all');
    await ready();
    expect(store.getState().firstInsight).toBe(true);
  });

  it.each(['empty', 'zero support', 'building'])('keeps the reveal for a saved generation after %s', async input => {
    const read = vi.fn<FindingsClient['read']>().mockImplementationOnce(async request => {
      if (input === 'building') throw new FindingsClientError('building', 'Your topics aren’t ready yet.');
      const result = findingsResponse(request);
      if (input === 'empty') result.comparison.tasks = result.comparison.tasks.map(task => ({ ...task, rows: [] }));
      result.tasks = result.comparison.tasks;
      result.effective_window = result.comparison.effective_window!;
      result.evidence_page = { ...result.evidence_page, items: [], total: 0 };
      return parseFindings(result, request);
    }).mockImplementation(async request => parseFindings(findingsResponse(request), request));
    setup({ read });
    await vi.waitFor(() => expect(store.getState().status).toBe(input === 'building' ? 'building' : 'ready'));
    expect(store.getState().firstInsight).toBe(false);
    const next = { ...baseline, publication_revision: 3, publication_id: '1123456789ab4def8123456789abcdef' };
    store.actions.setContext(next, context(), 'all');
    await ready();
    expect(store.getState().result?.publication.publication_revision).toBe(next.publication_revision);
    expect(store.getState().firstInsight).toBe(true);
  });

  it('keeps raw context separate and clears it when the active category changes', async () => {
    setup({ context: vi.fn(async (request, source) => ({ schema_version: 'analytics-evidence-context.v2',
      reference: request.reference,
      checked_at: source.checked_at, anchor_index: 0,
      items: [{ reference: source.reference, text: source.text, direction: source.direction, browser_span: source.browser_span }],
      has_earlier_stored_items: false, has_later_stored_items: true })) }); await ready();
    const result = store.getState().result!;
    await store.actions.openSource(result.evidence_page.items[0].reference);
    await store.actions.showContext();
    expect(store.getState().sourceContext?.items).toHaveLength(1);
    expect(store.getState().result).toBe(result);
    store.actions.setContext(baseline, context(), 'all', { task: 'message_topics', category_id: 'synthetic-topic' });
    expect(store.getState().sourceContext).toBeNull();
    expect(store.getState().source).toBeNull();
  });

  it('binds surrounding messages to the verified source and rejects late context after closing', async () => {
    let resolve!: (value: Awaited<ReturnType<FindingsClient['context']>>) => void;
    const api = setup({ context: vi.fn(() => new Promise((done) => { resolve = done; })) }); await ready();
    const reference = store.getState().result!.evidence_page.items[0].reference;
    await store.actions.openSource(reference);
    const source = store.getState().source!;
    expect(source).not.toBeNull();
    const pending = store.actions.showContext();
    expect(api.context).toHaveBeenCalledWith(expect.objectContaining({ reference, expected_publication_id: baseline.publication_id }), source, expect.any(AbortSignal));
    store.actions.closeSource();
    resolve({ schema_version: 'analytics-evidence-context.v2', reference, checked_at: source.checked_at, anchor_index: 0,
      items: [{ reference, text: source.text, direction: source.direction, browser_span: source.browser_span }],
      has_earlier_stored_items: false, has_later_stored_items: false });
    await pending;
    expect(store.getState().sourceContext).toBeNull();
    expect(store.getState().contextLoading).toBe(false);
  });

  it('owns category identity and resets both pages across task/category changes', async () => {
    const api = setup(); await ready();
    await store.actions.read(1);
    const category = { task: 'message_topics' as const, category_id: 'synthetic-topic' };
    store.actions.setContext(baseline, context(), 'all', category);
    category.category_id = 'mutated';
    await ready();
    expect(api.read).toHaveBeenLastCalledWith(expect.objectContaining({ evidence_offset: 0, conversation_offset: 0,
      category_filter: { task: 'message_topics', category_id: 'synthetic-topic' } }), expect.any(AbortSignal));
    await store.actions.read();
    expect(store.getState().result?.schema_version).toBe('analytics-findings.v5');
    store.actions.setContext(baseline, context(), 'all', { task: 'concept_mentions', category_id: 'synthetic-mention' });
    expect(store.getState().result).toBeNull(); await ready();
    expect(store.getState().result?.evidence_page.total).toBe(2);
  });
  it('finishes the active page before changing category and aborts stale source dialogs', async () => {
    let resolveRead!: (value: FindingsResponse) => void;
    const read = vi.fn<FindingsClient['read']>().mockImplementationOnce(() => new Promise((done) => { resolveRead = done; }))
      .mockImplementation(async (request) => parseFindings(findingsFilteredResponse(request), request));
    let resolveSource!: (value: SourceEvidence) => void;
    const evidence = vi.fn<FindingsClient['evidence']>(() => new Promise((done) => { resolveSource = done; }));
    setup({ read, evidence }); await vi.waitFor(() => expect(read).toHaveBeenCalledTimes(1));
    const firstSignal = read.mock.calls[0][1] as AbortSignal;
    store.actions.setContext(baseline, context(), 'all', { task: 'concept_mentions', category_id: 'synthetic-mention' });
    expect(read).toHaveBeenCalledOnce();
    expect(firstSignal.aborted).toBe(false);
    resolveRead(findingsResponse()); await ready();
    expect(read).toHaveBeenCalledTimes(2);
    expect(store.getState().result?.evidence_page.total).toBe(2);
    const reference = store.getState().result!.evidence_page.items[0].reference;
    const pending = store.actions.openSource(reference);
    store.actions.setContext(baseline, context(), 'all', { task: 'message_topics', category_id: 'synthetic-topic' });
    expect(store.getState().source).toBeNull();
    resolveSource(findingsSource(reference)); await pending; await ready();
    expect((evidence.mock.calls[0][1] as AbortSignal).aborted).toBe(true);
    expect(store.getState().source).toBeNull();
    expect(store.getState().result?.evidence_page.items[0].task).toBe('message_topics');
  });
  it('reads only the accepted baseline and resolves only evidence from its current page', async () => {
    const api = setup(); await ready();
    expect(api.read).toHaveBeenCalledWith(expect.objectContaining({ baseline, direction: 'all', conversation_ref: null }), expect.any(AbortSignal));
    const ref = store.getState().result!.evidence_page.items[1].reference;
    await store.actions.openSource({ ...ref, message_ref: `m1:${'9'.repeat(64)}` });
    expect(api.evidence).not.toHaveBeenCalled();
    await store.actions.openSource(ref);
    expect(store.getState().source?.reference.span).toEqual({ start: 14, end: 18 });
  });
  it('aborts and discards a late summary after an account switch', async () => {
    let resolve!: (value: FindingsResponse) => void;
    const read = vi.fn<FindingsClient['read']>(() => new Promise<FindingsResponse>((done) => { resolve = done; }));
    setup({ read }); await vi.waitFor(() => expect(read).toHaveBeenCalled());
    const signal = read.mock.calls[0][1] as AbortSignal;
    store.actions.setContext(null, { ...context(), creatorAccountId: 'another-synthetic-account' }, 'all');
    resolve(findingsResponse()); await Promise.resolve();
    expect(signal.aborted).toBe(true); expect(store.getState().result).toBeNull(); expect(store.getState().source).toBeNull();
  });
  it('finishes the active read before opening a new generation', async () => {
    let resolve!: (value: FindingsResponse) => void;
    const read = vi.fn<FindingsClient['read']>().mockImplementationOnce(() => new Promise((done) => { resolve = done; }))
      .mockImplementation(async (request) => parseFindings(findingsResponse(request), request));
    setup({ read }); await vi.waitFor(() => expect(read).toHaveBeenCalledTimes(1));
    store.actions.setContext({ ...baseline, publication_revision: 3, publication_id: '1123456789ab4def8123456789abcdef' }, context(), 'all');
    expect(read.mock.calls[0][1]?.aborted).toBe(false);
    resolve(findingsResponse()); await ready();
    expect(read).toHaveBeenCalledTimes(2);
    expect(store.getState().result?.publication.publication_revision).toBe(3);
  });
  it('discards a late summary after the requested dates change', async () => {
    let resolve!: (value: FindingsResponse) => void;
    let release!: () => void;
    const pending = new Promise<void>(done => { release = done; });
    const read = vi.fn<FindingsClient['read']>().mockImplementationOnce(() => new Promise((done) => { resolve = done; }))
      .mockImplementation(async (request) => {
        await pending;
        return parseFindings(findingsResponse(request), request);
      });
    setup({ read }); await vi.waitFor(() => expect(read).toHaveBeenCalledTimes(1));
    const next = { ...baseline, requested_window: { ...baseline.requested_window, start: '2026-09-19T00:00:00.000Z' } };
    store.actions.setContext(next, context(), 'all');
    expect(read.mock.calls[0][1]?.aborted).toBe(false);
    resolve(findingsResponse());
    await vi.waitFor(() => expect(read).toHaveBeenCalledTimes(2));
    expect(store.getState().result).toBeNull();
    expect(store.getState().firstInsight).toBe(false);
    release(); await ready();
    expect(store.getState().result?.requested_window.start).toBe(next.requested_window.start);
    expect(store.getState().firstInsight).toBe(true);
  });
  it('discards a pending source when filters or source revision change', async () => {
    let resolve!: (value: SourceEvidence) => void;
    const evidence = vi.fn(() => new Promise<SourceEvidence>((done) => { resolve = done; }));
    setup({ evidence }); await ready();
    const reference = store.getState().result!.evidence_page.items[1].reference;
    const pending = store.actions.openSource(reference);
    store.actions.setContext(baseline, context(), 'outbound');
    resolve(findingsSource(reference)); await pending;
    expect(store.getState().source).toBeNull(); await ready();
    expect(store.getState().result?.direction).toBe('outbound');
    const result = store.getState().result;
    store.actions.setContext(baseline, { ...context(), projection: { ...context().projection, canonical_revision: 8 } }, 'outbound');
    expect(store.getState().result).toBe(result);
    const late = store.actions.openSource(result!.evidence_page.items[1].reference);
    store.actions.setContext({ ...baseline, publication_id: '1123456789ab4def8123456789abcdef',
      publication_revision: 3, source_revision: 8 }, context(), 'outbound');
    expect(store.getState().result).toBeNull();
    resolve(findingsSource(reference)); await late; await ready();
    expect(store.getState().source).toBeNull();
    expect(store.getState().result?.publication.source_revision).toBe(8);
  });
  it('clears stale source text and refuses a changed source version', async () => {
    const api = setup(); await ready();
    const ref = store.getState().result!.evidence_page.items[1].reference;
    await store.actions.openSource(ref); expect(store.getState().source).not.toBeNull();
    vi.mocked(api.evidence).mockResolvedValueOnce(findingsSource({ ...ref, source_version_digest: `sha256:${'9'.repeat(64)}` }));
    await store.actions.openSource(ref);
    expect(store.getState().source).toBeNull(); expect(store.getState().sourceError).toMatch(/may have changed or been removed/);
  });
  it('refuses mixed immutable snapshots across evidence pages', async () => {
    const api = setup(); await ready();
    vi.mocked(api.read).mockImplementationOnce(async (request) => ({ ...findingsResponse(request), publication: { ...findingsResponse(request).publication, publication_revision: 3, publication_id: '1123456789ab4def8123456789abcdef' } }));
    await store.actions.read(1);
    expect(store.getState().result).toBeNull(); expect(store.getState().status).toBe('error');
  });
  it('retains a subset snapshot across pages and rejects a changed task declaration', async () => {
    const api = setup({ read: vi.fn(async (request) => parseFindings(findingsSubsetResponse(request), request)) }); await ready();
    expect(store.getState().result?.tasks.map((task) => task.task)).toEqual(['concept_mentions']);
    await store.actions.read(1); await ready();
    expect(store.getState().result?.evidence_page.items[0].reference.span).toEqual({ start: 14, end: 18 });
    vi.mocked(api.read).mockImplementationOnce(async (request) => parseFindings(findingsSubsetResponse(request, ['message_topics', 'concept_mentions']), request));
    await store.actions.read(1);
    expect(store.getState().result).toBeNull(); expect(store.getState().status).toBe('error');
  });
  it('requests ten messages without a conversation filter and aborts all work on disposal', async () => {
    const api = setup(); await ready();
    expect(api.read).toHaveBeenLastCalledWith(expect.objectContaining({ conversation_ref: null, evidence_limit: 10 }), expect.any(AbortSignal));
    store.actions.dispose(); expect(store.getState().result).toBeNull(); expect(store.getState().source).toBeNull();
  });
});

it('distinguishes a quote timeout from a failed verification', async () => {
  setup({ evidence: limitedQuestions.evidence });
  await ready();
  await store.actions.openSource(store.getState().result!.evidence_page.items[0].reference);
  expect(store.getState().sourceError).toBe('Opening this quote took too long. Try again.');
  expect(store.getState().source).toBeNull();
});

it('retries surrounding messages in place without asking to refresh the results', async () => {
  const api = setup();
  await ready();
  await store.actions.openSource(store.getState().result!.evidence_page.items[0].reference);
  const source = store.getState().source;
  await store.actions.showContext();
  expect(store.getState().contextError).toBe('We couldn’t open the surrounding messages. Try again.');
  expect(store.getState().source).toBe(source);
  await store.actions.showContext();
  expect(api.context).toHaveBeenCalledTimes(2);
  expect(api.read).toHaveBeenCalledTimes(1);
});

it('removes a quote whose report is no longer available during expansion', async () => {
  setup({ context: async () => { throw new QuestionApiError('stale', 'Expired', true); } });
  await ready();
  await store.actions.openSource(store.getState().result!.evidence_page.items[0].reference);
  expect(store.getState().source).toBeTruthy();
  await store.actions.showContext();
  expect(store.getState()).toMatchObject({ source: null, sourceError: 'This message is no longer available.',
    contextError: null, contextLoading: false });
});

it('retires the selected quote before the next findings publication read finishes', async () => {
  const api = setup();
  await ready();
  const next = { ...context(), publications: { metrics: 'one', findings: 'one' } };
  store.actions.setContext(baseline, next, 'all');
  await ready();
  const reference = store.getState().result!.evidence_page.items[1].reference;
  await store.actions.openSource(reference);
  store.actions.setContext(baseline, { ...next, publications: { metrics: 'two', findings: 'one' } }, 'all');
  expect(store.getState().source).toBeTruthy();
  const reads = vi.mocked(api.read).mock.calls.length;
  store.actions.setContext(baseline, { ...next, publications: { metrics: 'two', findings: 'two' } }, 'all');
  expect(store.getState().source).toBeNull();
  expect(store.getState().sourceContext).toBeNull();
  expect(api.read).toHaveBeenCalledTimes(reads);
});
