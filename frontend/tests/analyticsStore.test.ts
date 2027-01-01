import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  adaptAnalyticsReadModel, AnalyticsClientError, AnalyticsContractError, classifyAnalyticsModel,
  lastMonth, type AnalyticsUpdateDocument,
} from '../src/analytics';
import { createAnalyticsStore } from '../src/store/analyticsStore';
import { createBridgeTransportStore } from '../src/store/transportStore';
import { identity } from '../src/story-only/findingsFixtures';
import { analyticsUpdateFixture } from './analyticsFixture';

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((onResolve, onReject) => {
    resolve = onResolve;
    reject = onReject;
  });
  return { promise, resolve, reject };
}

afterEach(() => vi.useRealTimers());

it('refreshes after authoritative data changes without losing invalidations during a read', async () => {
  vi.useFakeTimers();
  const source = createBridgeTransportStore();
  source.bindAccount('creator-1'); source.setConnection('connected');
  const listeners = new Set<() => void>();
  let revision = 1;
  const projectionSource = { subscribe: (listener: () => void) => { listeners.add(listener); return () => { listeners.delete(listener); }; },
    getState: () => ({ ...source.getState(), viewRevision: revision,
      projection: { ...source.getState().projection, canonical_revision: revision, projected_revision: revision } }) };
  const pending = deferred<AnalyticsUpdateDocument>();
  const fetchUpdate = vi.fn().mockResolvedValueOnce(analyticsUpdateFixture()).mockReturnValueOnce(pending.promise)
    .mockResolvedValue(analyticsUpdateFixture());
  const store = createAnalyticsStore({ source: projectionSource, fetchUpdate });
  await store.getState().actions.activate();
  revision = 2; listeners.forEach(listener => listener());
  await vi.advanceTimersByTimeAsync(1000);
  expect(fetchUpdate).toHaveBeenCalledTimes(2);
  revision = 3; listeners.forEach(listener => listener());
  revision = 4; listeners.forEach(listener => listener());
  expect(fetchUpdate).toHaveBeenCalledTimes(2);
  pending.resolve(analyticsUpdateFixture());
  await vi.advanceTimersByTimeAsync(1000);
  expect(fetchUpdate).toHaveBeenCalledTimes(3);
  store.getState().actions.deactivate();
  revision = 5; listeners.forEach(listener => listener());
  await vi.advanceTimersByTimeAsync(10_000);
  expect(fetchUpdate).toHaveBeenCalledTimes(3);
  expect(listeners.size).toBe(0);
});

it('refreshes after reconnect even when the canonical revision is unchanged', async () => {
  vi.useFakeTimers();
  const source = createBridgeTransportStore();
  source.bindAccount('creator-1'); source.setConnection('connected');
  const listeners = new Set<() => void>();
  const projectionSource = {
    subscribe: (listener: () => void) => { listeners.add(listener); return () => { listeners.delete(listener); }; },
    getState: () => ({ ...source.getState(), viewRevision: 1 }),
  };
  const fetchUpdate = vi.fn().mockRejectedValueOnce(new Error('Disconnected')).mockResolvedValue(analyticsUpdateFixture());
  const store = createAnalyticsStore({ source: projectionSource, fetchUpdate });
  await store.getState().actions.activate();
  source.setConnection('disconnected'); listeners.forEach(listener => listener());
  source.setConnection('connected'); listeners.forEach(listener => listener());
  await vi.advanceTimersByTimeAsync(1000);
  expect(fetchUpdate).toHaveBeenCalledTimes(2);
  expect(store.getState().state.status).toBe('model');
  store.getState().actions.deactivate();
});

const signIn = (source: ReturnType<typeof createBridgeTransportStore>, account: string) => {
  source.bindAccount(account);
  source.acceptSession({ creator_account_id: account, binding: 'scope', connection_id: 'one',
    bridge_session_id: 'reader', negotiated_protocol_version: '2', server_version: '1' });
};

function publications(source: ReturnType<typeof createBridgeTransportStore>) {
  const account = source.getState().creatorAccountId!;
  let graph = 0, report = 0;
  function publish() {
    if (source.getState().creatorAccountId !== account) return;
    source.setSystem({ creator_account_id: account, processing_mode: 'realtime', readiness: 'ready',
      updated_at: new Date().toISOString(), detail: null, publications: { metrics: String(graph), findings: String(report) } });
  }
  publish();
  return { metrics: () => { graph++; publish(); }, findings: () => { report++; publish(); } };
}

it('reloads saved analytics on publication with no conversation revision change and coalesces overlapping notices', async () => {
  vi.useFakeTimers();
  const source = createBridgeTransportStore();
  source.bindAccount('creator-1'); source.setConnection('connected');
  const changed = publications(source).metrics;
  const pending = deferred<AnalyticsUpdateDocument>();
  const original = analyticsUpdateFixture();
  const newer = JSON.parse(JSON.stringify(original), (key, value) =>
    key === 'source_revision' ? value + 1 : value) as AnalyticsUpdateDocument;
  const fetchUpdate = vi.fn().mockResolvedValueOnce(analyticsUpdateFixture()).mockReturnValueOnce(pending.promise)
    .mockResolvedValue(newer);
  const store = createAnalyticsStore({ source, fetchUpdate });
  await store.getState().actions.activate();
  const revision = source.getState().projection.canonical_revision;
  changed(); changed(); changed();
  await vi.advanceTimersByTimeAsync(0);
  expect(fetchUpdate).toHaveBeenCalledTimes(2);
  changed(); changed();
  pending.resolve(analyticsUpdateFixture());
  await vi.advanceTimersByTimeAsync(0);
  // Some fake timers defer a zero-delay task scheduled during a tick to the next millisecond.
  await vi.advanceTimersByTimeAsync(1);
  expect(fetchUpdate).toHaveBeenCalledTimes(3);
  expect(source.getState().projection.canonical_revision).toBe(revision);
  expect(store.getState().state.data?.sourceRevision).toBe(newer.source_revision);
  store.getState().actions.deactivate();
  changed();
  await vi.advanceTimersByTimeAsync(60000);
  expect(fetchUpdate).toHaveBeenCalledTimes(3);
});

it('retires old publication callbacks and reads on disconnect before reopening for the current account', async () => {
  vi.useFakeTimers();
  const source = createBridgeTransportStore();
  signIn(source, 'creator-1');
  const old = publications(source).metrics;
  const pending = deferred<AnalyticsUpdateDocument>();
  const fetchUpdate = vi.fn().mockResolvedValueOnce(analyticsUpdateFixture()).mockReturnValueOnce(pending.promise)
    .mockResolvedValue(analyticsUpdateFixture());
  const store = createAnalyticsStore({ source, fetchUpdate });
  await store.getState().actions.activate();
  old(); await vi.advanceTimersByTimeAsync(0);
  expect(fetchUpdate).toHaveBeenCalledTimes(2);
  source.markDisconnected(true);
  expect(fetchUpdate.mock.calls[1][0].signal.aborted).toBe(true);
  expect(store.getState().state.data).not.toBeNull();
  source.bindAccount('creator-2');
  expect(store.getState().state.data).toBeNull();
  signIn(source, 'creator-2');
  old(); pending.resolve(analyticsUpdateFixture());
  await vi.advanceTimersByTimeAsync(10);
  expect(fetchUpdate).toHaveBeenCalledTimes(3);
  publications(source).metrics(); await vi.advanceTimersByTimeAsync(0);
  expect(fetchUpdate).toHaveBeenCalledTimes(4);
  store.getState().actions.deactivate();
});

it('coalesces report notices independently and rejects a late response from a closed session', async () => {
  vi.useFakeTimers();
  const source = createBridgeTransportStore();
  signIn(source, 'creator-1');
  const report = publications(source).findings;
  const pending = deferred<typeof identity>();
  const late = deferred<typeof identity>();
  const readPublication = vi.fn().mockReturnValueOnce(pending.promise).mockResolvedValueOnce(identity)
    .mockReturnValueOnce(late.promise).mockRejectedValue(new Error('denied'));
  const fetchUpdate = vi.fn().mockResolvedValue(analyticsUpdateFixture());
  const store = createAnalyticsStore({ source, fetchUpdate, readPublication });
  await store.getState().actions.activate();
  report(); report(); report();
  expect(readPublication).toHaveBeenCalledOnce();
  expect(readPublication.mock.calls[0][1].aborted).toBe(false);
  pending.resolve(identity); await vi.advanceTimersByTimeAsync(0);
  expect(readPublication).toHaveBeenCalledTimes(2);
  expect(fetchUpdate).toHaveBeenCalledOnce();
  expect(store.getState().publication).toEqual(identity);
  report();
  source.markDisconnected(true);
  expect(readPublication.mock.calls[2][1].aborted).toBe(true);
  expect(store.getState().publication).toEqual(identity);
  source.bindAccount('creator-2');
  expect(store.getState().publication).toBeNull();
  signIn(source, 'creator-2');
  late.resolve(identity); report();
  await vi.advanceTimersByTimeAsync(0);
  expect(readPublication).toHaveBeenCalledTimes(4);
  expect(readPublication.mock.calls[3][0]).toBe('creator-2');
  expect(store.getState().publication).toBeNull();
  store.getState().actions.deactivate();
});

it.each([false, true])('accepts a not-prepared lookup without a metrics-triggered retry (later notice: %s)', async (laterNotice) => {
  vi.useFakeTimers();
  const source = createBridgeTransportStore();
  source.bindAccount('creator-1'); source.setConnection('connected');
  const reportChanged = publications(source).findings;
  const metrics = deferred<AnalyticsUpdateDocument>();
  const fetchUpdate = vi.fn().mockReturnValue(metrics.promise);
  const readPublication = vi.fn().mockResolvedValueOnce(null).mockRejectedValueOnce(new Error('notice read failed'))
    .mockResolvedValue(identity);
  const store = createAnalyticsStore({ source, fetchUpdate, readPublication });
  try {
    const activated = store.getState().actions.activate();
    await vi.advanceTimersByTimeAsync(0);
    if (laterNotice) {
      reportChanged?.();
      await vi.advanceTimersByTimeAsync(0);
    }
    metrics.resolve(analyticsUpdateFixture());
    await activated;
    expect(readPublication).toHaveBeenCalledTimes(laterNotice ? 2 : 1);
    expect(store.getState().publication).toBeNull();
  } finally {
    store.getState().actions.deactivate();
  }
});

function baseline(document: AnalyticsUpdateDocument): AnalyticsUpdateDocument {
  const result = structuredClone(document);
  result.analyzer_provenance.forEach((item) => {
    item.mode = 'baseline';
    item.calibration_status = 'not_calibrated';
  });
  result.creator_metrics!.provenance.mode = 'baseline';
  result.creator_metrics!.provenance.calibration_status = 'not_calibrated';
  result.response_time_metrics.provenance.mode = 'baseline';
  result.response_time_metrics.provenance.calibration_status = 'not_calibrated';
  result.all_conversations_model = false;
  return result;
}

describe('analytics session store', () => {
  it('classifies a calibrated frame and each independent baseline source', () => {
    const update = analyticsUpdateFixture();
    // The fixture shares this object with the response metrics.
    update.creator_metrics!.provenance = { ...update.creator_metrics!.provenance };
    expect(classifyAnalyticsModel(adaptAnalyticsReadModel(update, lastMonth))).toBe('model');
    const mixed = { ...update, all_conversations_model: false };
    expect(classifyAnalyticsModel(adaptAnalyticsReadModel(mixed, lastMonth))).toBe('baseline');
    for (const source of [update.analyzer_provenance[0], update.creator_metrics!.provenance,
      update.response_time_metrics.provenance]) {
      source.calibration_status = 'not_calibrated';
      expect(classifyAnalyticsModel(adaptAnalyticsReadModel(update, lastMonth))).toBe('baseline');
      source.calibration_status = 'calibrated';
      source.mode = 'baseline';
      expect(classifyAnalyticsModel(adaptAnalyticsReadModel(update, lastMonth))).toBe('baseline');
      source.mode = 'model';
    }
  });

  it('fetches once on activate and resets to loading on deactivate', async () => {
    const store = createAnalyticsStore({
      fetchUpdate: vi.fn().mockResolvedValue(analyticsUpdateFixture()),
    });
    expect(store.getState().state.status).toBe('loading');

    await store.getState().actions.activate();
    expect(store.getState().state.status).toBe('model');

    store.getState().actions.deactivate();
    expect(store.getState().state).toMatchObject({ status: 'loading', data: null });
  });

  it('does not fetch again while already active', async () => {
    const fetchUpdate = vi.fn().mockResolvedValue(analyticsUpdateFixture());
    const store = createAnalyticsStore({ fetchUpdate });
    await store.getState().actions.activate();
    await store.getState().actions.activate();
    expect(fetchUpdate).toHaveBeenCalledTimes(1);
  });

  it('classifies baseline, building, unavailable and error states with the required retention policy', async () => {
    const fetchUpdate = vi.fn().mockResolvedValue(baseline(analyticsUpdateFixture()));
    const store = createAnalyticsStore({ fetchUpdate });
    await store.getState().actions.activate();
    expect(store.getState().state.status).toBe('baseline');

    fetchUpdate.mockRejectedValueOnce(new AnalyticsClientError({
      status: 503,
      code: 'projection_building',
      message: 'building',
      availability: 'building',
    }));
    await store.getState().actions.refresh();
    expect(store.getState().state).toMatchObject({ status: 'building', previousStatus: 'baseline' });
    expect(store.getState().state.data).not.toBeNull();

    fetchUpdate.mockRejectedValueOnce(new AnalyticsClientError({
      status: 404,
      code: 'analytics_unavailable',
      message: 'unavailable',
      availability: 'unavailable',
    }));
    await store.getState().actions.refresh();
    expect(store.getState().state).toMatchObject({ status: 'unavailable', data: null });

    fetchUpdate.mockRejectedValueOnce(new AnalyticsClientError({
      status: 401,
      code: 'authentication_failed',
      message: 'authentication failed',
    }));
    await store.getState().actions.refresh();
    // The sign-in page follows. Until then the panel waits, without the results.
    expect(store.getState().state).toMatchObject({ status: 'loading', data: null });

    fetchUpdate.mockRejectedValueOnce(new AnalyticsClientError({
      status: 403,
      code: 'forbidden',
      message: 'forbidden',
    }));
    await store.getState().actions.refresh();
    expect(store.getState().state).toMatchObject({ status: 'error', data: null, message: null, failure: { recovery: 'none' } });
  });

  it('applies latest-request-wins and aborts stale refreshes', async () => {
    const first = deferred<AnalyticsUpdateDocument>();
    const second = deferred<AnalyticsUpdateDocument>();
    const fetchUpdate = vi
      .fn()
      .mockImplementationOnce(() => first.promise)
      .mockImplementationOnce(() => second.promise);
    const store = createAnalyticsStore({ fetchUpdate });

    const activation = store.getState().actions.activate();
    const secondRefresh = store.getState().actions.refresh();
    const newest = analyticsUpdateFixture();
    newest.topics[0].volume = 9;
    second.resolve(newest);
    await secondRefresh;
    first.resolve(analyticsUpdateFixture());
    await activation;

    expect(store.getState().state.data?.topics[0].volume).toBe(9);
    expect((fetchUpdate.mock.calls[0][0].signal as AbortSignal).aborted).toBe(true);
  });

  it('rejects a start date after the end date without issuing a request', async () => {
    const fetchUpdate = vi.fn().mockResolvedValue(analyticsUpdateFixture());
    const store = createAnalyticsStore({ fetchUpdate });
    await store.getState().actions.activate();
    fetchUpdate.mockClear();

    await store.getState().actions.setDateRange({ startDate: '2026-06-30', endDate: '2026-06-01' });
    expect(fetchUpdate).not.toHaveBeenCalled();
    expect(store.getState().state).toMatchObject({ status: 'error', message: 'The start date must not be after the end date.', failure: null });
  });

  it('never touches browser storage', async () => {
    const getItem = vi.spyOn(Storage.prototype, 'getItem');
    const setItem = vi.spyOn(Storage.prototype, 'setItem');
    const store = createAnalyticsStore({
      fetchUpdate: vi.fn().mockResolvedValue(analyticsUpdateFixture()),
    });
    await store.getState().actions.activate();
    expect(getItem).not.toHaveBeenCalled();
    expect(setItem).not.toHaveBeenCalled();
    getItem.mockRestore();
    setItem.mockRestore();
  });
});



it('distinguishes an empty publication from a failed update and keeps the last publication', async () => {
  vi.useFakeTimers();
  const { FindingsClientError } = await import('../src/analytics/findingsClient');
  const source = createBridgeTransportStore();
  source.bindAccount('creator-1');
  source.setConnection('connected');
  const pending = deferred<null>();
  const readPublication = vi.fn().mockReturnValueOnce(pending.promise).mockResolvedValueOnce(identity)
    .mockRejectedValueOnce(new FindingsClientError('building', 'Your topics aren’t ready yet.'));
  const store = createAnalyticsStore({ source, fetchUpdate: vi.fn().mockResolvedValue(analyticsUpdateFixture()),
    readPublication });
  await store.getState().actions.activate();
  try {
    expect(store.getState().publicationStatus).toBe('pending');
    pending.resolve(null);
    await vi.advanceTimersByTimeAsync(0);
    expect(store.getState().publicationStatus).toBe('unavailable');
    await store.getState().actions.refreshFindings();
    expect(store.getState().publicationStatus).toBe('available');
    expect(store.getState().publication).toEqual(identity);
    await store.getState().actions.refreshFindings();
    expect(store.getState().publicationStatus).toBe('available');
    expect(store.getState().publication).toEqual(identity);
  } finally { store.getState().actions.deactivate(); }
});

it.each(['shown', 'missing'])('reads a report that is being built again, and says so only while it is %s', async report => {
  vi.useFakeTimers();
  const { FindingsClientError } = await import('../src/analytics/findingsClient');
  const source = createBridgeTransportStore();
  source.bindAccount('creator-1');
  source.setConnection('connected');
  const readPublication = vi.fn().mockRejectedValue(new FindingsClientError('building', ''));
  if (report === 'shown') readPublication.mockResolvedValueOnce(identity);
  const store = createAnalyticsStore({ source, fetchUpdate: vi.fn().mockResolvedValue(analyticsUpdateFixture()), readPublication });
  const { actions } = store.getState();
  const shown = () => { const { publicationStatus, publicationFailure } = store.getState(); return [publicationStatus, publicationFailure]; };
  await actions.activate();
  try {
    if (report === 'shown') await actions.refreshFindings();
    await vi.advanceTimersByTimeAsync(2999);
    expect(shown()).toEqual([report === 'shown' ? 'available' : 'pending', null]);
    await vi.advanceTimersByTimeAsync(1);
    expect(shown()).toEqual([report === 'shown' ? 'available' : 'building', null]);
    readPublication.mockResolvedValue(identity);
    await vi.advanceTimersByTimeAsync(30_000);
    expect(shown()).toEqual(['available', null]);
  } finally { actions.deactivate(); }
});

it.each([
  ['repeats', 3000], ['invalid', 0], ['none', 0],
] as const)('says what follows when the shown report can’t be read again: %s', async (recovery, after) => {
  vi.useFakeTimers();
  const { FindingsClientError } = await import('../src/analytics/findingsClient');
  const source = createBridgeTransportStore();
  source.bindAccount('creator-1');
  source.setConnection('connected');
  const readPublication = vi.fn().mockResolvedValueOnce(identity).mockRejectedValue(new FindingsClientError('error', '', recovery));
  const store = createAnalyticsStore({ source, fetchUpdate: vi.fn().mockResolvedValue(analyticsUpdateFixture()), readPublication });
  const { actions } = store.getState();
  await actions.activate();
  try {
    await actions.refreshFindings();
    if (after) {
      await vi.advanceTimersByTimeAsync(after - 1);
      expect(store.getState().publicationFailure).toBeNull();
      await vi.advanceTimersByTimeAsync(1);
    }
    expect(store.getState()).toMatchObject({ publicationFailure: { recovery }, publication: recovery === 'none' ? null : identity });
    readPublication.mockResolvedValue(identity);
    if (after) await vi.advanceTimersByTimeAsync(30_000);
    else await actions.refreshFindings();
    expect(store.getState()).toMatchObject({ publicationFailure: null, publication: identity, publicationStatus: 'available' });
  } finally { actions.deactivate(); }
});

it('keeps internal verification details out of the analytics failure card', async () => {
  vi.useFakeTimers();
  const fetchUpdate = vi.fn().mockRejectedValue(new AnalyticsContractError());
  const store = createAnalyticsStore({ fetchUpdate });
  try {
    await store.getState().actions.activate();
    await vi.advanceTimersByTimeAsync(3000);
    expect(store.getState().state).toMatchObject({ status: 'error', message: null, failure: { recovery: 'repeats' } });
  } finally { store.getState().actions.deactivate(); }
});

it('says that it keeps trying when a failed read is repeated', async () => {
  vi.useFakeTimers();
  const fetchUpdate = vi.fn().mockRejectedValue(new DOMException('Timed out', 'TimeoutError'));
  const store = createAnalyticsStore({ fetchUpdate });
  try {
    await store.getState().actions.activate();
    await vi.advanceTimersByTimeAsync(12_000);
    expect(store.getState().state).toMatchObject({ status: 'error', message: null, failure: { recovery: 'repeats' } });
    const calls = fetchUpdate.mock.calls.length;
    await vi.advanceTimersByTimeAsync(30_000);
    expect(fetchUpdate.mock.calls.length).toBeGreaterThan(calls);
  } finally { store.getState().actions.deactivate(); }
});

it('backs off pending publication reads until ready and stops when inactive', async () => {
  const { FindingsClientError } = await import('../src/analytics/findingsClient');
  vi.useFakeTimers();
  const source = createBridgeTransportStore();
  source.bindAccount('synthetic'); source.setConnection('connected');
  const readPublication = vi.fn().mockRejectedValue(new FindingsClientError('building', 'Pending'));
  const store = createAnalyticsStore({ source, fetchUpdate: async () => analyticsUpdateFixture(),
    readPublication });
  const actions = store.getState().actions;
  try {
    await actions.activate();
    await vi.advanceTimersByTimeAsync(0);
    for (const delay of [2000, 4000, 8000, 16000, 30000, 30000]) {
      const count = readPublication.mock.calls.length;
      await vi.advanceTimersByTimeAsync(delay - 1);
      expect(readPublication).toHaveBeenCalledTimes(count);
      await vi.advanceTimersByTimeAsync(1);
      expect(readPublication).toHaveBeenCalledTimes(count + 1);
    }
    readPublication.mockResolvedValueOnce(identity);
    await vi.advanceTimersByTimeAsync(30000);
    expect(store.getState().publication).toEqual(identity);
    const count = readPublication.mock.calls.length;
    await vi.advanceTimersByTimeAsync(60000);
    expect(readPublication).toHaveBeenCalledTimes(count);
    await actions.refreshFindings();
    actions.deactivate();
    await vi.advanceTimersByTimeAsync(60000);
    expect(readPublication).toHaveBeenCalledTimes(count + 1);
  } finally { actions.deactivate(); }
});

it('reads each changed Bridge head once and keeps two independent publication reads', async () => {
  vi.useFakeTimers();
  const source = createBridgeTransportStore();
  source.bindAccount('creator-1');
  source.acceptSession({ creator_account_id: 'creator-1', binding: 'scope', connection_id: 'one',
    bridge_session_id: 'reader', negotiated_protocol_version: '2', server_version: '1' });
  const hints = (metrics: string, findings: string) => source.setSystem({
    creator_account_id: 'creator-1', processing_mode: 'realtime', readiness: 'ready',
    updated_at: new Date().toISOString(), detail: null, publications: { metrics, findings },
  });
  const fetchUpdate = vi.fn().mockResolvedValue(analyticsUpdateFixture());
  const readPublication = vi.fn().mockResolvedValue(identity);
  const store = createAnalyticsStore({ source, fetchUpdate, readPublication });
  hints('a', 'f');
  await store.getState().actions.activate();
  try {
    expect(fetchUpdate).toHaveBeenCalledOnce();
    expect(readPublication).toHaveBeenCalledOnce();
    hints('b', 'f');
    hints('b', 'f');
    await vi.advanceTimersByTimeAsync(1);
    expect(fetchUpdate).toHaveBeenCalledTimes(2);
    expect(readPublication).toHaveBeenCalledOnce();
    const held = deferred<typeof identity>();
    readPublication.mockReturnValueOnce(held.promise);
    hints('b', 'g');
    expect(store.getState().publication).toEqual(identity);
    for (let n = 0; n < 100; n++) hints('b', 'g' + n);
    expect(readPublication).toHaveBeenCalledTimes(2);
    held.resolve(identity);
    await vi.advanceTimersByTimeAsync(1);
    expect(readPublication).toHaveBeenCalledTimes(3);
    expect(fetchUpdate).toHaveBeenCalledTimes(2);
    hints('b', 'g99');
    await vi.advanceTimersByTimeAsync(1);
    expect(readPublication).toHaveBeenCalledTimes(3);
    readPublication.mockRejectedValueOnce(new Error('missed'));
    hints('b', 'g100');
    await vi.advanceTimersByTimeAsync(1);
    hints('b', 'g100');
    await vi.advanceTimersByTimeAsync(1998);
    expect(readPublication).toHaveBeenCalledTimes(4);
    await vi.advanceTimersByTimeAsync(1);
    expect(readPublication).toHaveBeenCalledTimes(5);
    expect(store.getState().publication).toEqual(identity);
    const old = deferred<typeof identity>();
    readPublication.mockReturnValueOnce(old.promise).mockResolvedValueOnce(null);
    hints('b', 'g101');
    source.acceptSession({ ...source.getState().session!, binding: 'replacement' });
    old.resolve(identity);
    await vi.advanceTimersByTimeAsync(1001);
    expect(store.getState().publication).toBeNull();
    expect(fetchUpdate).toHaveBeenCalledTimes(3);
    expect(readPublication).toHaveBeenCalledTimes(7);
  } finally { store.getState().actions.deactivate(); }
});

it('uses only committed heads even when the binding has not arrived', async () => {
  vi.useFakeTimers();
  const open = vi.fn();
  vi.stubGlobal('EventSource', open);
  const source = createBridgeTransportStore();
  source.bindAccount('creator-1'); source.setConnection('connected');
  const fetchUpdate = vi.fn().mockResolvedValue(analyticsUpdateFixture());
  const store = createAnalyticsStore({ source, fetchUpdate, readPublication: async () => identity });
  try {
    await store.getState().actions.activate();
    expect(open).not.toHaveBeenCalled();
    source.setSystem({ creator_account_id: 'creator-1', processing_mode: 'realtime', readiness: 'ready',
      updated_at: new Date().toISOString(), detail: null, publications: { metrics: 'next', findings: 'new' } });
    await vi.advanceTimersByTimeAsync(1);
    expect(fetchUpdate).toHaveBeenCalledTimes(2);
  } finally { store.getState().actions.deactivate(); vi.unstubAllGlobals(); }
});
