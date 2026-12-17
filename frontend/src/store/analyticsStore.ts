import { createStore, type StoreApi, useStore } from 'zustand';

import { bridgeTransportStore, type BridgeTransportStore } from './transportStore';
import {
  AnalyticsClientError,
  AnalyticsContractError,
  adaptAnalyticsReadModel,
  classifyAnalyticsModel,
  fetchAnalyticsUpdate,
  readFindingsPublication, samePublication, type FindingsPublication,
  type AnalyticsDateRange,
  type AnalyticsFrameStatus,
  type AnalyticsReadModel,
  type AnalyticsReadState,
} from '../analytics';
import { FindingsClientError } from '../analytics/findingsClient';
import { subscribeAnalyticsPublications, type SubscribePublications } from '../analytics/publicationEvents';
import { analyticsDeadline, readiness, subscribeReadiness } from '../services/startupReadiness';


interface AnalyticsStoreActions {
  activate(): Promise<void>;
  deactivate(): void;
  refresh(): Promise<void>;
  refreshFindings(): Promise<void>;
  setDateRange(range: AnalyticsDateRange): Promise<void>;
}

export interface AnalyticsStoreState {
  state: AnalyticsReadState;
  publication: FindingsPublication | null;
  publicationStatus: 'pending' | 'unavailable' | 'available';
  dateRange: AnalyticsDateRange;
  actions: AnalyticsStoreActions;
}

interface AnalyticsStoreDependencies {
  fetchUpdate?: typeof fetchAnalyticsUpdate;
  readPublication?: typeof readFindingsPublication;
  source?: Pick<BridgeTransportStore, 'getState' | 'subscribe'>;
  subscribePublications?: SubscribePublications;
}

const loadingState = (): AnalyticsReadState => ({
  status: 'loading',
  data: null,
  isRefreshing: false,
  message: 'Loading your analytics…',
});

function frameStatus(state: AnalyticsReadState): AnalyticsFrameStatus | null {
  if (state.status === 'baseline' || state.status === 'model') return state.status;
  if (state.status === 'building' || state.status === 'error') return state.previousStatus;
  return null;
}

function frameData(state: AnalyticsReadState): AnalyticsReadModel | null {
  return state.data;
}

function isValidRange(range: AnalyticsDateRange): boolean {
  return !range.startDate || !range.endDate || range.startDate <= range.endDate;
}

/**
 * Session-bound analytics read model. Authority comes entirely from the same-origin
 * bridge session cookie the browser attaches to `fetchAnalyticsUpdate` requests — there
 * is no ticket, account parameter, or bootstrap document to bind here. `activate`/
 * `deactivate` mirror the `websocketService.connect`/`disconnect` lifecycle in `App`.
 */
export function createAnalyticsStore(
  dependencies: AnalyticsStoreDependencies = {},
): StoreApi<AnalyticsStoreState> {
  const fetchUpdate = dependencies.fetchUpdate ?? fetchAnalyticsUpdate;
  let active = false;
  let activeRequest: AbortController | null = null;
  let requestSequence = 0;
  const source = dependencies.source ?? bridgeTransportStore;
  const subscribePublications = dependencies.subscribePublications ?? subscribeAnalyticsPublications;
  let closePublications: (() => void) | null = null;
  let publicationScope = '';
  let publicationSequence = 0;
  let metricsReady = false;
  let initialFindingsRetry = true;
  let unsubscribe: (() => void) | null = null;
  let refreshTimer: ReturnType<typeof setTimeout> | null = null;
  let pendingInvalidation = false;
  let pendingDelay = 1000;
  let retryCount = 0;
  let sourceKey = '';
  const currentSourceKey = () => {
    const value = source.getState();
    return value.connection === 'connected' && !value.reconnectGrace && value.viewRevision !== null
      ? `${value.creatorAccountId}:${value.projection.canonical_revision}:${value.projection.projected_revision}:${value.projection.status}:${value.coverage.generation_id}:${value.coverage.status}` : '';
  };

  return createStore<AnalyticsStoreState>((set, get) => {
    let reportRead: AbortController | null = null;
    let reportPending = false;
    let waitingForMetrics = false;
    let reportTimer: ReturnType<typeof setTimeout> | null = null;
    let reportDelay = 2000;
    function cancelReportTimer() {
      if (reportTimer !== null) clearTimeout(reportTimer);
      reportTimer = null;
    }
    const takeInitialFindingsRetry = () => {
      if (!active || !publicationScope || !metricsReady || !initialFindingsRetry || reportRead) return false;
      initialFindingsRetry = false;
      return !get().publication;
    };

    function settleInitialFailure() {
      if (!waitingForMetrics || activeRequest || refreshTimer !== null) return;
      waitingForMetrics = false;
      set({ publication: null, publicationStatus: 'unavailable' });
    }

    const invalidate = () => {
      requestSequence += 1;
      activeRequest?.abort();
      activeRequest = null;
    };

    const handleError = (
      error: unknown,
      sequence: number,
      priorData: AnalyticsReadModel | null,
      priorStatus: AnalyticsFrameStatus | null,
      allowPriorFrame: boolean,
    ) => {
      if (
        (error instanceof DOMException && error.name === 'AbortError') ||
        !active ||
        sequence !== requestSequence
      ) return;

      const message =
        error instanceof AnalyticsContractError
          ? 'We couldn’t open these results. Try again.'
          : error instanceof AnalyticsClientError ? error.message : 'Check your connection and try again.';
      if (error instanceof AnalyticsClientError) {
        if (error.status === 401 || error.status === 403) {
          set({ state: { status: 'error', data: null, isRefreshing: false, message, previousStatus: null } });
          return;
        }
        if (error.status === 404 || (error.status === 503 && error.availability === 'unavailable')) {
          set({ state: { status: 'unavailable', data: null, isRefreshing: false, message } });
          return;
        }
        if (error.status === 503 && error.availability === 'building') {
          set({
            state: {
              status: 'building',
              data: allowPriorFrame ? priorData : null,
              isRefreshing: false,
              message,
              previousStatus: allowPriorFrame ? priorStatus : null,
            },
          });
          return;
        }
      }
      set({
        state: {
          status: 'error',
          data: allowPriorFrame ? priorData : null,
          isRefreshing: false,
          message,
          previousStatus: allowPriorFrame ? priorStatus : null,
        },
      });
    };

    const scheduleRefresh = (delay = 1000) => {
      pendingDelay = pendingInvalidation ? Math.min(pendingDelay, delay) : delay;
      pendingInvalidation = true;
      if (!active || activeRequest || refreshTimer !== null) return;
      refreshTimer = setTimeout(() => {
        refreshTimer = null;
        pendingInvalidation = false;
        pendingDelay = 1000;
        void refresh();
      }, pendingDelay);
    };

    const refresh = async (): Promise<void> => {
      if (!active) return;
      const { state, dateRange } = get();
      const priorData = frameData(state);
      const priorStatus = frameStatus(state);
      const allowPriorFrame = priorData !== null && priorStatus !== null;
      invalidate();
      const controller = new AbortController();
      activeRequest = controller;
      const sequence = requestSequence;

      if (!allowPriorFrame) {
        set({ state: loadingState() });
      } else {
        set({
          state: {
            status: priorStatus,
            data: priorData,
            isRefreshing: true,
            message:
              priorStatus === 'baseline'
                ? 'These results are early estimates.'
                : null,
          },
        });
      }

      try {
        const update = await fetchUpdate({ range: dateRange, signal: controller.signal });
        if (!active || sequence !== requestSequence) return;
        const model = adaptAnalyticsReadModel(update);
        const status = classifyAnalyticsModel(model);
        metricsReady = true;
        set({
          state: {
            status,
            data: model,
            isRefreshing: false,
            message: status === 'baseline' ? 'These results are early estimates.' : null,
          },
        });
        if (takeInitialFindingsRetry()) void refreshFindings();
      } catch (error) {
        handleError(error, sequence, priorData, priorStatus, allowPriorFrame);
      } finally {
        if (sequence === requestSequence) {
          activeRequest = null;
          if (pendingInvalidation) scheduleRefresh(pendingDelay);
          else if (get().state.status === 'building' && retryCount < 5) scheduleRefresh(2000 * 2 ** retryCount++);
          else settleInitialFailure();
        }
      }
    };

    const refreshFindings = async () => {
      const account = source.getState().creatorAccountId;
      if (!active || !account || !publicationScope) return;
      cancelReportTimer();
      reportPending = false;
      waitingForMetrics = false;
      reportRead?.abort();
      const controller = new AbortController();
      reportRead = controller;
      const cancelDeadline = analyticsDeadline(() => controller.abort());
      try {
        const publication = await (dependencies.readPublication ?? readFindingsPublication)(account, controller.signal);
        if (reportRead !== controller) return;
        controller.signal.throwIfAborted();
        initialFindingsRetry = false;
        if (!publication) {
          set({ publication: null, publicationStatus: 'unavailable' });
        } else {
          const previous = get().publication;
          if (!previous || !samePublication(publication, previous)) set({ publication, publicationStatus: 'available' });
        }
      } catch (error) {
        if (reportRead === controller) {
          const building = error instanceof FindingsClientError && error.state === 'building';
          waitingForMetrics = initialFindingsRetry && !metricsReady && !building;
          const retrying = building || initialFindingsRetry || reportPending;
          set({ publication: null, publicationStatus: retrying ? 'pending' : 'unavailable' });
        }
      } finally {
        cancelDeadline();
        if (reportRead === controller) {
          reportRead = null;
          const retry = takeInitialFindingsRetry();
          const waiting = get().publicationStatus === 'pending';
          if (!waiting) reportDelay = 2000;
          if (reportPending || retry) void refreshFindings();
          else if (waitingForMetrics) settleInitialFailure();
          else if (waiting && active && publicationScope) {
            reportTimer = setTimeout(() => {
              reportDelay = Math.min(30000, reportDelay * 2);
              void refreshFindings();
            }, reportDelay);
          }
        }
      }
    };

    const stopPublications = (keepPublication = false) => {
      cancelReportTimer();
      reportDelay = 2000;
      reportPending = false;
      reportRead?.abort();
      reportRead = null;
      metricsReady = false;
      waitingForMetrics = false;
      initialFindingsRetry = true;
      if (!keepPublication) set({ publication: null, publicationStatus: 'pending' });
      publicationSequence += 1;
      closePublications?.();
      closePublications = null;
      publicationScope = '';
    };

    let heldScope = '';
    let revision: number | undefined;
    let awaitingSnapshot = false;
    let frameAccount = source.getState().creatorAccountId;
    const stopMetrics = () => {
      if (refreshTimer !== null) clearTimeout(refreshTimer);
      refreshTimer = null;
      pendingInvalidation = false;
      pendingDelay = 1000;
      sourceKey = '';
      invalidate();
    };
    const reconcilePublications = () => {
      const value = source.getState();
      const owner = JSON.stringify([value.creatorAccountId, value.session?.bridge_session_id]);
      const realtime = value.connection === 'connected' && value.readModelState === 'realtime';
      const changedAccount = frameAccount !== value.creatorAccountId;
      frameAccount = value.creatorAccountId;
      if (changedAccount) {
        stopMetrics();
        set({ state: loadingState() });
        awaitingSnapshot = false;
      }
      const grace = value.reconnectGrace && !changedAccount && !value.protocolError?.fatal;
      if (grace && publicationScope) {
        heldScope = publicationScope;
        awaitingSnapshot = true;
        stopPublications(true);
        stopMetrics();
      }
      if (grace && heldScope && (!value.session || owner === heldScope) && !realtime) return;
      if (realtime) awaitingSnapshot = false;
      const scope = !awaitingSnapshot && value.connection === 'connected' && frameAccount ? owner : '';
      const previousRevision = revision;
      if (realtime) revision = value.projection.canonical_revision;
      if (!heldScope && scope === publicationScope) return;
      const resuming = realtime && scope === heldScope && previousRevision === revision;
      const previous = publicationScope || heldScope;
      heldScope = '';
      stopPublications(resuming);
      if (previous) {
        stopMetrics();
        if (!resuming) set({ state: loadingState() });
      }
      if (!scope) return;
      publicationScope = scope;
      const sequence = publicationSequence;
      const readPublication = () => {
        if (!active || sequence !== publicationSequence) return;
        retryCount = 0;
        // A commit notification supersedes the delayed safety read. Coalesce
        // events during a read into exactly one following authoritative read.
        if (refreshTimer !== null) clearTimeout(refreshTimer);
        refreshTimer = null;
        scheduleRefresh(0);
      };
      const readReport = () => {
        if (!active || sequence !== publicationSequence) return;
        if (reportRead) reportPending = true;
        else void refreshFindings();
      };
      let closeStream: (() => void) | null = null;
      let interrupted = false;
      const syncStream = () => {
        const startup = readiness();
        if (startup && startup.analytics !== 'ready') {
          if (closeStream) interrupted = true;
          closeStream?.();
          closeStream = null;
        } else if (!closeStream) {
          closeStream = subscribePublications(readPublication, () => { readPublication(); readReport(); }, readReport);
          if (interrupted) {
            // Recover changes missed while the stream was closed. Waiting reads resume themselves.
            interrupted = false;
            if (!activeRequest) readPublication();
            if (!reportRead) readReport();
          }
        }
      };
      const unsubscribeStartup = subscribeReadiness(syncStream);
      closePublications = () => { unsubscribeStartup(); closeStream?.(); };
      syncStream();
      readReport();
    };

    const actions: AnalyticsStoreActions = {
      async activate() {
        if (active) return;
        active = true;
        sourceKey = currentSourceKey();
        unsubscribe = source.subscribe(() => {
          reconcilePublications();
          const next = awaitingSnapshot ? '' : currentSourceKey();
          if (!next) { sourceKey = ''; return; }
          if (next === sourceKey) return;
          sourceKey = next;
          retryCount = 0;
          scheduleRefresh();
        });
        reconcilePublications();
        set({ state: loadingState() });
        await refresh();
      },
      deactivate() {
        active = false;
        heldScope = '';
        revision = undefined;
        awaitingSnapshot = false;
        unsubscribe?.(); unsubscribe = null;
        stopPublications();
        if (refreshTimer !== null) clearTimeout(refreshTimer);
        refreshTimer = null;
        pendingInvalidation = false;
        pendingDelay = 1000;
        retryCount = 0;
        sourceKey = '';
        invalidate();
        set({ state: loadingState() });
      },
      refresh, refreshFindings,
      async setDateRange(dateRange) {
        if (!isValidRange(dateRange)) {
          const current = get().state;
          set({
            state: {
              status: 'error',
              data: frameData(current),
              isRefreshing: false,
              message: 'The start date must not be after the end date.',
              previousStatus: frameStatus(current),
            },
          });
          return;
        }
        set({ dateRange });
        await refresh();
      },
    };

    return {
      state: loadingState(),
      publication: null,
      publicationStatus: 'pending',
      dateRange: { startDate: '', endDate: '' },
      actions,
    };
  });
}

export const analyticsStore = createAnalyticsStore();
export function useAnalyticsStore<T>(selector: (state: AnalyticsStoreState) => T): T {
  return useStore(analyticsStore, selector);
}
export const analyticsStoreActions = analyticsStore.getState().actions;

export function setAnalyticsStoryState(state: AnalyticsReadState): () => void {
  if (!import.meta.env.DEV) return () => undefined;
  const previous = analyticsStore.getState();
  analyticsStore.setState({ state });
  return () => analyticsStore.setState({ state: previous.state });
}
