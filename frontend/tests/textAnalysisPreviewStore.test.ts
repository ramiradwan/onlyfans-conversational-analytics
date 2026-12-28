import { findingsSource } from '../src/story-only/findingsFixtures';
import { webcrypto } from 'node:crypto';

import { stalledBody } from './questionFixture';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import outcomeFixture from '../../shared/nlp/application/v1/fixtures/preview-outcome.json';
import savedFixture from '../../shared/nlp/application/v1/fixtures/preview-saved.json';
import prepareRecord from '../../shared/nlp/application/v1/fixtures/client-prepare-intent.json';
import { parseSavedPreview, textAnalysisDigest, verifyPreviewOutcome, type ClientIntentRecord, type PreviewOutcome } from '../src/analytics/textAnalysisContract';
import { startWith } from './programFixture';
import { connectionLost } from '../src/services/startupReadiness';
import { createTextAnalysisApi, TextAnalysisApiError, type TextAnalysisApi } from '../src/services/textAnalysisApi';
import { createTextAnalysisClient } from '../src/services/textAnalysisClient';
import { createTextAnalysisPreviewStore, type TextAnalysisPreviewStore } from '../src/store/textAnalysisPreviewStore';
import { createBridgeTransportStore } from '../src/store/transportStore';

let store: TextAnalysisPreviewStore;
beforeEach(() => vi.stubGlobal('crypto', webcrypto));
afterEach(() => { store?.actions.dispose(); vi.unstubAllGlobals(); });
function context() {
  return { ...createBridgeTransportStore().getState(), creatorAccountId: 'example-account', connection: 'connected' as const,
    session: { creator_account_id: 'example-account', connection_id: 'connection-a', bridge_session_id: 'session-a', negotiated_protocol_version: '2' as const, server_version: '1' } };
}
async function fixture() {
  let outcome: PreviewOutcome | null = null;
  const saved = await parseSavedPreview(savedFixture, savedFixture.output.contribution_id), records = new Map<string, ClientIntentRecord>();
  const api = {
    current: vi.fn<TextAnalysisApi['current']>(), command: vi.fn<TextAnalysisApi['command']>(), commandReceipt: vi.fn<TextAnalysisApi['commandReceipt']>(),
    prepare: vi.fn<TextAnalysisApi['prepare']>(async (body) => {
      outcome = await verifyPreviewOutcome({ ...outcomeFixture, request: body,
        confirmation: { ...outcomeFixture.confirmation, external_key: body.external_key } }, body.external_key); return outcome;
    }),
    outcome: vi.fn<TextAnalysisApi['outcome']>(async (key) => outcome?.request.external_key === key ? outcome : null),
    confirm: vi.fn<TextAnalysisApi['confirm']>(async () => { outcome = { ...outcome!, receipt: { ...outcome!.receipt, state: 'pending' } }; return outcome; }),
    savedList: vi.fn<TextAnalysisApi['savedList']>().mockResolvedValue({ items: [{ contribution_id: saved.output.contribution_id }], next_after: null }),
    saved: vi.fn<TextAnalysisApi['saved']>().mockResolvedValue(saved),
    evidence: vi.fn<TextAnalysisApi['evidence']>(async (_contributionId, reference) => ({ ...findingsSource(reference, {
      text: '😀 echo echo', browser_span: reference.span ? { start: reference.span.start + 1, end: reference.span.end + 1 } : null }),
      location: { conversation_id: 'example-conversation', message_id: 'example-message' } })),
    retain: vi.fn<TextAnalysisApi['retain']>(async (intent) => {
      const record = { ...intent, schema_version: 'text-analysis-client-intent-record.v1' as const,
        body_sha256: await textAnalysisDigest(intent.body), retained_at: '2026-10-25T00:00:00Z' } as ClientIntentRecord;
      records.set(`${intent.kind}:${intent.key}`, record); return record;
    }),
    retained: vi.fn<TextAnalysisApi['retained']>(async (kind, key) => records.get(`${kind}:${key}`) ?? null),
    retainedList: vi.fn<TextAnalysisApi['retainedList']>().mockResolvedValue({ items: [], next_after: null }),
  } satisfies TextAnalysisApi;
  store = createTextAnalysisPreviewStore(createTextAnalysisClient(api));
  store.actions.setContext(context(), 'creator-ceo', 'example-account');
  await vi.waitFor(() => expect(store.getState().busy).toBe(false));
  return { api, saved };
}
describe('preview recovery and saved output state', () => {
  it('discovers without mutation or projection readiness, then reads only the selected saved output', async () => {
    const { api, saved } = await fixture();
    expect(context().projection.status).not.toBe('current');
    expect(api.prepare).not.toHaveBeenCalled(); expect(api.retain).not.toHaveBeenCalled(); expect(api.current).not.toHaveBeenCalled();
    await store.actions.openSaved(saved.output.contribution_id);
    expect(store.getState().saved).toEqual(saved); expect(api.saved).toHaveBeenCalledTimes(1);
  });
  it('requires explicit confirmation of the original prepared scope and never confirms recovery reads', async () => {
    const { api } = await fixture();
    await store.actions.prepare(outcomeFixture.request.expected_profile_sha256);
    const original = store.getState().outcome!;
    expect(original.receipt.state).toBe('prepared'); expect(api.confirm).not.toHaveBeenCalled();
    await store.actions.recover({ kind: 'preview_prepare', key: original.request.external_key });
    expect(api.confirm).not.toHaveBeenCalled();
    await store.actions.confirm();
    expect(api.confirm).toHaveBeenCalledWith(original.request.external_key, original.confirmation, expect.any(AbortSignal));
    expect(store.getState().outcome?.receipt.state).toBe('pending');
  });
  it('preserves a lost-retain intent through empty refresh and retries only its original key', async () => {
    const { api } = await fixture(); api.retain.mockRejectedValueOnce(new Error('unknown retention'));
    await store.actions.prepare(outcomeFixture.request.expected_profile_sha256);
    const before = store.getState().observations[0]; expect(before.state).toBe('unknown');
    await store.actions.refresh();
    expect(store.getState().observations[0]).toEqual(before);
    await store.actions.prepare(outcomeFixture.request.expected_profile_sha256); expect(api.retain).toHaveBeenCalledTimes(1);
    await store.actions.recover(before.locator);
    const checked = store.getState().observations[0]; expect(checked).toMatchObject({ state: 'unretained', intent: before.intent });
    await store.actions.retry(checked);
    expect(api.retain.mock.calls[1][0].key).toBe(before.locator.key); expect(api.prepare).toHaveBeenCalledTimes(1);
  });
  it('blocks a new preview until keyset recovery completes and preserves unresolved previous pages', async () => {
    const { api } = await fixture();
    const record = { ...prepareRecord, schema_version: 'text-analysis-client-intent-record.v1',
      body_sha256: await textAnalysisDigest(prepareRecord.body), retained_at: '2026-10-25T00:00:00Z' } as ClientIntentRecord;
    api.retainedList.mockResolvedValueOnce({ items: [record], next_after: { kind: record.kind, key: record.key } });
    await store.actions.refresh();
    await store.actions.prepare(outcomeFixture.request.expected_profile_sha256); expect(api.prepare).not.toHaveBeenCalled();
    api.retainedList.mockResolvedValueOnce({ items: [], next_after: null });
    await store.actions.refresh({ kind: record.kind, key: record.key });
    expect(store.getState().observations[0].locator.key).toBe(record.key);
    expect(store.getState().observations[0].state).toBe('absent');
  });
  it('preserves a prepared original across empty later pages and failures until its own read proves terminal', async () => {
    const { api } = await fixture(); await store.actions.prepare(outcomeFixture.request.expected_profile_sha256);
    const original = store.getState().outcome!, key = original.request.external_key;
    const record = await api.retained('preview_prepare', key); expect(record).not.toBeNull();
    api.retainedList.mockResolvedValueOnce({ items: [record!], next_after: { kind: 'preview_prepare', key } });
    await store.actions.refresh();
    api.retainedList.mockResolvedValueOnce({ items: [], next_after: null });
    await store.actions.refresh({ kind: 'preview_prepare', key });
    expect(store.getState().outcome).toEqual(original);
    expect(store.getState().observations[0]).toMatchObject({ state: 'resolved', result: { receipt: { state: 'prepared' } } });
    api.retainedList.mockRejectedValueOnce(new Error('unavailable')); await store.actions.refresh();
    await store.actions.prepare(outcomeFixture.request.expected_profile_sha256);
    expect(api.prepare).toHaveBeenCalledTimes(1); expect(api.retain).toHaveBeenCalledTimes(1);
    api.outcome.mockResolvedValueOnce({ ...original, receipt: { ...original.receipt, state: 'failed', terminal_reason: 'empty' } });
    await store.actions.recover({ kind: 'preview_prepare', key });
    expect(store.getState().outcome?.receipt.terminal_reason).toBe('empty');
    await store.actions.prepare(outcomeFixture.request.expected_profile_sha256);
    expect(api.prepare).toHaveBeenCalledTimes(2);
    expect(api.retain.mock.calls[1][0].key).not.toBe(key);
  });
  it('keeps complete empty and incomplete terminal outcomes separate and never fetches nonexistent output', async () => {
    const { api } = await fixture();
    api.prepare.mockImplementationOnce(async (body) => ({ ...await verifyPreviewOutcome({ ...outcomeFixture, request: body,
      confirmation: { ...outcomeFixture.confirmation, external_key: body.external_key } }, body.external_key),
      receipt: { ...outcomeFixture.receipt, state: 'failed', terminal_reason: 'empty' } }));
    await store.actions.prepare(outcomeFixture.request.expected_profile_sha256);
    expect(store.getState().outcome?.receipt).toMatchObject({ state: 'failed', terminal_reason: 'empty' });
    expect(api.saved).not.toHaveBeenCalled(); expect(store.getState().saved).toBeNull();
  });
  it('opens only shown references and verifies the selected repeated Unicode occurrence', async () => {
    const { api, saved } = await fixture(); await store.actions.openSaved(saved.output.contribution_id);
    const mention = saved.output.summaries.find((item) => item.kind === 'mention_category')!.evidence[1].reference;
    await store.actions.openSource({ ...mention, message_ref: `m1:${'f'.repeat(64)}` }); expect(api.evidence).not.toHaveBeenCalled();
    await store.actions.openSource(mention);
    expect(api.evidence).toHaveBeenCalledWith(saved.output.contribution_id, mention, expect.any(AbortSignal));
    expect(store.getState().source?.items[0].browser_span).toEqual({ start: 8, end: 12 });
    expect(store.getState().source?.items[0].text.slice(8, 12)).toBe('echo');
    api.evidence.mockRejectedValueOnce(new TextAnalysisApiError('conflict', 409)); await store.actions.openSource(mention);
    expect(store.getState()).toMatchObject({ saved: null, source: null, sourceLoading: false,
      sourceError: 'This message is no longer available.', retrySource: undefined });
  });
  it.each(['session', 'disconnect', 'role'] as const)('clears saved/source state and ignores delayed source reads after %s changes', async (change) => {
    const { api, saved } = await fixture(); await store.actions.openSaved(saved.output.contribution_id);
    const reference = saved.output.summaries[1].evidence[0].reference;
    let release!: () => void;
    const source = await api.evidence(saved.output.contribution_id, reference);
    api.evidence.mockImplementationOnce(() => new Promise((resolve) => { release = () => resolve(source); }));
    const work = store.actions.openSource(reference);
    await vi.waitFor(() => expect(release).toBeTypeOf('function'));
    const next = context(); next.session.bridge_session_id = 'session-b';
    store.actions.setContext(change === 'disconnect' ? { ...next, session: null, connection: 'disconnected' } : next,
      change === 'role' ? 'operator' : 'creator-ceo', 'example-account');
    release(); await work; expect(store.getState()).toMatchObject({ saved: null, source: null, sourceLoading: false });
  });
});

it.each([0, 1])('takes an open preview and its quote away with the first state after a lost connection only when it tells of a removal: %i', async removals => {
  const stop = startWith({ removals: 0 });
  try {
    const { saved } = await fixture();
    const { session, ...here } = context();
    const bound = { ...here, session: { ...session, binding: 'scope' } };
    store.actions.setContext(bound, 'creator-ceo', 'example-account');
    await vi.waitFor(() => expect(store.getState().busy).toBe(false));
    await store.actions.openSaved(saved.output.contribution_id);
    await store.actions.openSource(saved.output.summaries[1].evidence[0].reference);
    const { source } = store.getState();
    expect(source).toBeTruthy();
    connectionLost();
    store.actions.setContext({ ...bound, connection: 'reconnecting' }, 'creator-ceo', 'example-account');
    expect(store.getState()).toMatchObject({ saved, source });
    stop.push({ removals });
    expect(store.getState()).toMatchObject(removals ? { saved: null, source: null } : { saved, source });
  } finally { stop(); }
});

it('closes a preview quote on a removal in its conversation, and clears all results on an unnamed removal', async () => {
  const stop = startWith({ removals: 0 });
  try {
    const { saved } = await fixture();
    await store.actions.openSaved(saved.output.contribution_id);
    await store.actions.openSource(saved.output.summaries[1].evidence[0].reference);
    const { source } = store.getState();
    expect(source).toBeTruthy();
    stop.push({ removals: 1, removed_since: 0, removed: { another: 1 } });
    expect(store.getState()).toMatchObject({ saved, source });
    stop.push({ removals: 2, removed_since: 1, removed: { 'example-conversation': 2 } });
    expect(store.getState()).toMatchObject({ saved: null, source: null, savedIds: [] });
    await store.actions.openSaved(saved.output.contribution_id);
    expect(store.getState().saved).toBeTruthy();
    stop.push({ removals: 3, removed_since: 3 });
    expect(store.getState()).toMatchObject({ saved: null, source: null });
  } finally { stop(); }
});

it('does not let a preview read from before a removal restore the quote', async () => {
  const stop = startWith({ removals: 0 });
  try {
    const { api, saved } = await fixture();
    await store.actions.openSaved(saved.output.contribution_id);
    const reference = saved.output.summaries[1].evidence[0].reference;
    const source = await api.evidence(saved.output.contribution_id, reference);
    let release!: () => void;
    api.evidence.mockImplementationOnce(() => new Promise(resolve => { release = () => resolve(source); }));
    const opening = store.actions.openSource(reference);
    expect(store.getState().sourceLoading).toBe(true);
    stop.push({ removals: 1, removed_since: 0, removed: { 'example-conversation': 1 } });
    release();
    await opening;
    expect(store.getState()).toMatchObject({ saved: null, source: null, sourceLoading: false });
  } finally { stop(); }
});

it('withdraws an unverified preview and ignores an older passive list after a named removal', async () => {
  const stop = startWith({ removals: 0 });
  try {
    const { api, saved } = await fixture();
    const id = saved.output.contribution_id;
    await store.actions.openSaved(id);
    let release!: () => void;
    api.savedList.mockImplementationOnce(() => new Promise(resolve => {
      release = () => resolve({ items: [{ contribution_id: id }], next_after: null });
    })).mockResolvedValue({ items: [], next_after: null });
    window.dispatchEvent(new Event('pageshow'));
    await vi.waitFor(() => expect(release).toBeTypeOf('function'));
    const signal = api.savedList.mock.calls.at(-1)![1];
    expect(store.getState()).toMatchObject({ busy: false, saved, savedIds: [id], source: null });
    stop.push({ removals: 1, removed_since: 0, removed: { 'example-conversation': 1 } });
    expect(signal?.aborted).toBe(true);
    expect(store.getState()).toMatchObject({ saved: null, savedIds: [], source: null, outcome: null });
    const updates: string[][] = [];
    const unsubscribe = store.subscribe(state => updates.push(state.savedIds));
    release();
    await vi.waitFor(() => expect(api.savedList).toHaveBeenCalledTimes(3));
    unsubscribe();
    expect(updates.length).toBeGreaterThan(0);
    expect(updates.flat()).toEqual([]);
    expect(store.getState().saved).toBeNull();
  } finally { stop(); }
});

it('lets the reader reopen a preview quote after the local time limit', async () => {
  const { api, saved } = await fixture();
  await store.actions.openSaved(saved.output.contribution_id);
  const reference = saved.output.summaries[1].evidence[0].reference;
  const slow = createTextAnalysisApi({ csrf: () => 'synthetic', fetcher: (_url, init) => new Promise((_resolve, reject) => {
    init!.signal!.addEventListener('abort', () => reject(new DOMException('Cancelled', 'AbortError')));
  }) });
  api.evidence.mockImplementationOnce(slow.evidence);
  vi.useFakeTimers();
  try {
    const read = store.actions.openSource(reference);
    await vi.advanceTimersByTimeAsync(12_000);
    await read;
    expect(store.getState().sourceError).toBe('Opening this message took too long.');
    expect(store.getState().saved).toBe(saved);
    expect(store.getState().source).toBeNull();
  } finally { vi.useRealTimers(); }
  await store.actions.openSource(reference);
  expect(api.evidence).toHaveBeenCalledTimes(2);
  expect(store.getState().source?.reference).toEqual(reference);
});

it.each([401, 403, 404, 409, 503])('preserves a stalled preview HTTP failure %i', async status => {
  const { saved } = await fixture();
  const api = createTextAnalysisApi({ csrf: () => 'synthetic', fetcher: stalledBody(status) });
  vi.useFakeTimers();
  try {
    const read = api.evidence(saved.output.contribution_id, saved.output.summaries[1].evidence[0].reference)
      .catch((error: unknown) => error);
    await vi.advanceTimersByTimeAsync(12_000);
    expect(await read).toMatchObject({ status });
  } finally { vi.useRealTimers(); }
});

it('follows a new local preview page on return and revalidates the selected output without another action', async () => {
  const { api, saved } = await fixture();
  await store.actions.openSaved(saved.output.contribution_id);
  api.savedList.mockResolvedValue({ items: [], next_after: null });
  window.dispatchEvent(new Event('pageshow'));
  await vi.waitFor(() => expect(store.getState().savedIds).toEqual([]));
  expect(store.getState().saved).toEqual(saved);
  expect(api.saved).toHaveBeenCalledTimes(2);
  api.saved.mockRejectedValueOnce(new Error('withdrawn'));
  window.dispatchEvent(new Event('focus'));
  await vi.waitFor(() => expect(store.getState().saved).toBeNull());
  expect(api.prepare).not.toHaveBeenCalled();
  expect(api.confirm).not.toHaveBeenCalled();
});

it('lists a preview that another window saved, also one from a lost connection, and asks for nothing without a change', async () => {
  const { api, saved } = await fixture();
  const items = [{ contribution_id: saved.output.contribution_id }];
  const say = (text_analysis: string, more = {}) => store.actions.setContext({ ...context(),
    storage: { history: 'one', vault: null, text_analysis }, ...more }, 'creator-ceo', 'example-account');
  api.savedList.mockResolvedValue({ items: [], next_after: null });
  say('one');
  await vi.waitFor(() => expect(store.getState()).toMatchObject({ busy: false, savedIds: [] }));
  api.savedList.mockClear().mockResolvedValue({ items, next_after: null });
  for (let n = 0; n < 3; n++) say('one');
  expect(api.savedList).not.toHaveBeenCalled();
  say('two');
  await vi.waitFor(() => expect(store.getState()).toMatchObject({ busy: false, savedIds: [items[0].contribution_id] }));
  say('two', { session: null, connection: 'disconnected' });
  api.savedList.mockResolvedValue({ items: [], next_after: null });
  say('three');
  await vi.waitFor(() => expect(store.getState()).toMatchObject({ busy: false, readStatus: null, savedIds: [] }));
  expect(api.savedList).toHaveBeenCalledTimes(2);
});

it.each([[404, false], [409, false], [503, true], [null, true]])('after the failure %s asks again: %s', async (status, again) => {
  const { api } = await fixture();
  api.savedList.mockRejectedValue(new TextAnalysisApiError('unknown', status));
  vi.useFakeTimers();
  try {
    await store.actions.refresh();
    api.savedList.mockClear();
    await vi.advanceTimersByTimeAsync(60_000);
    expect(api.savedList.mock.calls.length > 0).toBe(again);
  } finally { vi.useRealTimers(); }
});

it.each(['opens', 'closes'])('takes a removed preview off the page when a quote %s during the read that finds out', async change => {
  const { api, saved } = await fixture();
  const reference = saved.output.summaries[1].evidence[0].reference;
  const removed = new TextAnalysisApiError('unknown', 404);
  await store.actions.openSaved(saved.output.contribution_id);
  if (change === 'closes') await store.actions.openSource(reference);
  let answer!: () => void;
  api.saved.mockImplementationOnce(() => new Promise((_resolve, reject) => { answer = () => reject(removed); })).mockRejectedValue(removed);
  api.savedList.mockResolvedValue({ items: [], next_after: null });
  store.actions.setContext({ ...context(), storage: { history: 'one', vault: null, text_analysis: 'removed' } }, 'creator-ceo', 'example-account');
  await vi.waitFor(() => expect(answer).toBeTypeOf('function'));
  if (change === 'closes') store.actions.closeSource();
  else await store.actions.openSource(reference);
  expect(store.getState().saved).toBe(saved);
  answer();
  await vi.waitFor(() => expect(store.getState()).toMatchObject({ busy: false, saved: null, savedIds: [], source: null }));
});

it('recovers the exact retained preview after a lost reply outside the first page', async () => {
  const { api } = await fixture();
  const original = api.prepare.getMockImplementation()!;
  api.prepare.mockImplementationOnce(async (...args) => { await original(...args); throw new Error('dropped'); });
  await store.actions.prepare(outcomeFixture.request.expected_profile_sha256);
  const key = api.prepare.mock.calls[0][0].external_key;
  expect(store.getState().observations[0].state).toBe('unknown');
  window.dispatchEvent(new Event('pageshow'));
  await vi.waitFor(() => expect(store.getState().outcome?.request.external_key).toBe(key));
  expect(api.prepare).toHaveBeenCalledOnce();
  expect(api.confirm).not.toHaveBeenCalled();
});

it('repairs the current saved page and rechecks the open selection separately', async () => {
  const { api, saved } = await fixture();
  const id = saved.output.contribution_id;
  api.savedList.mockImplementation(async after => after ? { items: [{ contribution_id: id }], next_after: null }
    : { items: [], next_after: id });
  await store.actions.refresh(undefined, id);
  await store.actions.openSaved(id);
  window.dispatchEvent(new Event('pageshow'));
  await vi.waitFor(() => expect(api.saved).toHaveBeenCalledTimes(2));
  expect(api.savedList.mock.calls.at(-1)?.[0]).toBe(id);
  expect(store.getState().nextSaved).toBeNull();
  expect(store.getState().savedIds).toEqual([id]);
});

it('detects an unresolved insertion before the current preview page', async () => {
  const { api } = await fixture();
  const cursor = { kind: 'preview_prepare' as const, key: crypto.randomUUID() };
  const key = '00000000-0000-4000-8000-000000000001';
  const item = await api.retain({ kind: cursor.kind, key, schema_version: 'text-analysis-client-intent.v1',
    body: { ...outcomeFixture.request, schema_version: 'text-analysis-preview-prepare.v1', external_key: key } });
  await store.actions.refresh(cursor);
  api.retainedList.mockImplementation(async after => after ? { items: [], next_after: null } : { items: [item], next_after: null });
  window.dispatchEvent(new Event('pageshow'));
  await vi.waitFor(() => expect(store.getState().observations.some(item => item.locator.key === key)).toBe(true));
  expect(store.getState().nextIntent).toBeNull();
  expect(api.prepare).not.toHaveBeenCalled();
});

it('rechecks the failed saved page and cancels the next read on disposal', async () => {
  const { api, saved } = await fixture();
  vi.useFakeTimers();
  try {
    const id = saved.output.contribution_id;
    api.savedList.mockRejectedValueOnce(new Error('unavailable'));
    await store.actions.refresh(undefined, id);
    await vi.advanceTimersByTimeAsync(1500);
    expect(api.savedList).toHaveBeenCalledTimes(3);
    expect(api.savedList.mock.calls.at(-1)?.[0]).toBe(id);
    expect(store.getState().savedIds).toEqual([id]);
    api.savedList.mockRejectedValueOnce(new Error('unavailable'));
    await store.actions.refresh();
    store.actions.dispose();
    await vi.advanceTimersByTimeAsync(60_000);
    expect(api.savedList).toHaveBeenCalledTimes(4);
  } finally { vi.useRealTimers(); }
});

it('finishes the preview list recovery when a displayed quote closes during the read', async () => {
  const { api, saved } = await fixture();
  await store.actions.openSaved(saved.output.contribution_id);
  await store.actions.openSource(saved.output.summaries[1].evidence[0].reference);
  expect(store.getState().source).toBeTruthy();
  vi.useFakeTimers();
  try {
    let finish!: () => void;
    api.retainedList.mockRejectedValueOnce(new Error('unavailable')).mockImplementationOnce(() =>
      new Promise(resolve => { finish = () => resolve({ items: [], next_after: null }); }));
    window.dispatchEvent(new Event('focus'));
    await vi.advanceTimersByTimeAsync(1500);
    expect(api.retainedList).toHaveBeenCalledTimes(3);
    store.actions.closeSource();
    finish();
    await vi.advanceTimersByTimeAsync(0);
    expect(store.getState()).toMatchObject({ busy: false, message: null, source: null });
    await store.actions.prepare(outcomeFixture.request.expected_profile_sha256);
    expect(api.prepare).toHaveBeenCalledOnce();
  } finally { vi.useRealTimers(); }
});
