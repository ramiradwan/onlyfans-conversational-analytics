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
import { ResultRead } from './resultRead';
import { FindingsClientError } from '../analytics/findingsClient';
import { resultVersion, onResultsRemoved, readiness, recheck, subscribeReadiness } from '../services/startupReadiness';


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
  publicationFailed?: boolean;
  /** A report that was open before a removal is renewed. Its fans can still be read. */
  publicationStatus: 'pending' | 'renewing' | 'unavailable' | 'available';
  dateRange: AnalyticsDateRange;
  actions: AnalyticsStoreActions;
}

interface AnalyticsStoreDependencies {
  fetchUpdate?: typeof fetchAnalyticsUpdate;
  readPublication?: typeof readFindingsPublication;
  source?: Pick<BridgeTransportStore, 'getState' | 'subscribe'>;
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
  let closePublications: (() => void) | null = null;
  let publicationScope = '';
  let publicationSequence = 0;
  let metricsReady = false;
  const metrics = new ResultRead();
  const reports = new ResultRead('findings');
  let unsubscribe: (() => void) | null = null;
  let refreshTimer: ReturnType<typeof setTimeout> | null = null;
  let pendingInvalidation = false;
  const waiting = (store: 'analytics' | 'findings' = 'analytics') => {
    const state = readiness()?.[store];
    return state === 'starting' || state === 'unavailable';
  };
  let pendingDelay = 1000;
  let sourceKey = '';
  const currentSourceKey = () => {
    const value = source.getState();
    if (value.session?.binding) {
      return value.connection === 'connected' && !value.reconnectGrace ? String(value.bindingRevision) : '';
    }
    return value.connection === 'connected' && !value.reconnectGrace && value.viewRevision !== null
      ? `${value.creatorAccountId}:${value.projection.canonical_revision}:${value.projection.projected_revision}:${value.projection.status}:${value.coverage.generation_id}:${value.coverage.status}` : '';
  };

  return createStore<AnalyticsStoreState>((set, get) => {
    let reportRead: AbortController | null = null;
    let reportPending = false;

    const invalidate = () => {
      requestSequence += 1;
      activeRequest?.abort();
      activeRequest = null;
    };

    const scheduleRefresh = (delay = 1000) => {
      pendingDelay = pendingInvalidation ? Math.min(pendingDelay, delay) : delay;
      pendingInvalidation = true;
      if (!active || activeRequest || refreshTimer !== null || waiting()) return;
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

      const version = resultVersion('metrics');
      const current = () => active && sequence === requestSequence && version === resultVersion('metrics') && !waiting();
      if (!metrics.retrying) {
        if (allowPriorFrame) set({ state: { status: priorStatus, data: priorData, isRefreshing: true,
          message: priorStatus === 'baseline' ? 'These results are early estimates.' : null } });
        else if (state.status !== 'renewing') set({ state: loadingState() });
      }
      try {
        const update = await metrics.run(controller, () => fetchUpdate({ range: dateRange, signal: controller.signal }));
        if (!current() || (priorData && pendingInvalidation && (pendingDelay === 0 || source.getState().session?.binding))) return;
        const model = adaptAnalyticsReadModel(update);
        const status = classifyAnalyticsModel(model);
        metrics.reset();
        metricsReady = true;
        set({
          state: {
            status,
            data: model,
            isRefreshing: false,
            message: status === 'baseline' ? 'These results are early estimates.' : null,
          },
        });
      } catch (error) {
        if (!current()) return;
        const client = error instanceof AnalyticsClientError ? error : null;
        const message = error instanceof AnalyticsContractError ? 'We couldn’t open these results. Try again.'
          : client?.message ?? 'The app keeps trying.';
        const denied = client?.status === 401 || client?.status === 403;
        const show = () => set({ state: { status: 'error', data: denied ? null : priorData,
          previousStatus: denied ? null : priorStatus, isRefreshing: false, message } });
        if (client?.status === 404) {
          metrics.reset();
          set({ state: { status: 'unavailable', data: null, isRefreshing: false, message } });
        } else if (!metrics.failed(error, refresh, priorData ? undefined : show)) show();
        else if (priorData && client?.availability === 'building') set({ state: { status: 'building', data: priorData,
          previousStatus: priorStatus, isRefreshing: false, message } });
        else if (priorData && priorStatus) set({ state: { status: priorStatus, data: priorData,
          isRefreshing: false, message: state.message } });
      } finally {
        if (sequence === requestSequence) {
          activeRequest = null;
          if (pendingInvalidation) scheduleRefresh(pendingDelay);
        }
      }
    };

    const refreshFindings = async () => {
      const account = source.getState().creatorAccountId;
      if (!active || !account || !publicationScope) return;
      reportPending = false;
      reportRead?.abort();
      const controller = reportRead = new AbortController();
      const version = resultVersion('findings');
      const current = () => reportRead === controller && version === resultVersion('findings') && !waiting('findings');
      const unavailable = (publicationFailed = false) => set({ publication: null, publicationStatus: 'unavailable', publicationFailed });
      try {
        const publication = await reports.run(controller, () =>
          (dependencies.readPublication ?? readFindingsPublication)(account, controller.signal));
        const previous = get().publication;
        if (!current() || (reportPending && previous)) return;
        reports.reset();
        if (!publication) unavailable();
        else if (!previous || !samePublication(publication, previous)) set({ publication, publicationStatus: 'available', publicationFailed: false });
      } catch (error) {
        if (!current()) return;
        // A shown report stays through every other wait. A fan's report has its own time.
        if (get().publication && error instanceof FindingsClientError && error.expired) return recheck('findings', 'starting');
        if (!reports.failed(error, refreshFindings, !get().publication ? () => unavailable(true) : undefined)
          && (!get().publication || error instanceof FindingsClientError && error.state === 'unavailable')) unavailable();
      } finally {
        if (reportRead === controller) {
          reportRead = null;
          if (reportPending && !waiting('findings')) void refreshFindings();
        }
      }
    };

    const stopPublications = (keepPublication = false) => {
      reportPending = keepPublication && (reportPending || Boolean(reportRead) || reports.retrying);
      reports.reset();
      reportRead?.abort();
      reportRead = null;
      metricsReady &&= keepPublication;
      if (!keepPublication) set({ publication: null, publicationStatus: 'pending', publicationFailed: false });
      publicationSequence += 1;
      closePublications?.();
      closePublications = null;
      publicationScope = '';
    };

    let heldScope = '';
    let revision: number | undefined;
    let awaitingSnapshot = false;
    let resumeMetrics = false;
    let frameAccount = source.getState().creatorAccountId;
    const stopMetrics = () => {
      metrics.reset();
      if (refreshTimer !== null) clearTimeout(refreshTimer);
      refreshTimer = null;
      pendingInvalidation = false;
      pendingDelay = 1000;
      sourceKey = '';
      invalidate();
    };
    const reconcilePublications = () => {
      const value = source.getState();
      const owner = JSON.stringify([value.creatorAccountId, value.session?.binding, value.session?.bridge_session_id]);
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
        resumeMetrics = pendingInvalidation || Boolean(activeRequest) || metrics.retrying;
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
      const resuming = realtime && scope === heldScope && (Boolean(value.publications) || previousRevision === revision);
      const previous = publicationScope || heldScope;
      heldScope = '';
      stopPublications(resuming);
      if (previous) {
        stopMetrics();
        if (!resuming && !(get().state.status === 'renewing' && scope === previous)) set({ state: loadingState() });
      }
      if (!scope) return;
      const returning = resuming && value.publications;
      if (returning) {
        sourceKey = currentSourceKey();
        if (resumeMetrics || !get().state.data) scheduleRefresh(0);
      }
      publicationScope = scope;
      const sequence = publicationSequence;
      const readPublication = () => {
        if (!active || sequence !== publicationSequence) return;
        // A commit notification supersedes the delayed safety read. Coalesce
        // events during a read into exactly one following authoritative read.
        if (refreshTimer !== null) clearTimeout(refreshTimer);
        refreshTimer = null;
        scheduleRefresh(0);
      };
      const readReport = () => {
        if (!active || sequence !== publicationSequence) return;
        if (reportRead || waiting('findings')) reportPending = true;
        else void refreshFindings();
      };
      let last = value.publications;
      closePublications = source.subscribe(() => {
        const heads = source.getState().publications;
        if (!heads || last === heads) return;
        const previous = last;
        last = heads;
        if (previous?.metrics !== heads.metrics) readPublication();
        if (previous?.findings !== heads.findings) readReport();
      });
      if (!returning || reportPending || !get().publication) readReport();
    };

    const actions: AnalyticsStoreActions = {
      async activate() {
        if (active) return;
        active = true;
        sourceKey = currentSourceKey();
        const stopRemoval = onResultsRemoved('metrics', () => {
          metrics.reset();
          if (get().state.data) {
            // Let the first read settle before draining its queued notification.
            if (metricsReady) invalidate();
            set({ state: { status: 'renewing', data: null, isRefreshing: false, message: null } });
          }
          if (refreshTimer !== null) clearTimeout(refreshTimer);
          refreshTimer = null;
          if (readiness()) scheduleRefresh(0);
        });
        const stopFindings = onResultsRemoved('findings', () => {
          reports.reset();
          if (get().publication) {
            reportRead?.abort();
            reportRead = null;
          }
          reportPending = true;
          const publicationStatus = get().publication || get().publicationStatus === 'renewing' ? 'renewing' : 'pending';
          set({ publication: null, publicationStatus, publicationFailed: false });
        });
        const stopReadiness = subscribeReadiness(() => {
          if (readiness()?.analytics === 'ready' && pendingInvalidation) scheduleRefresh(0);
          // Let the same system frame update its publication markers first.
          if (readiness()?.findings === 'ready' && reportPending && !reportRead) queueMicrotask(() => {
            if (reportPending && !reportRead && active && !waiting('findings')) void refreshFindings();
          });
        });
        const stopSource = source.subscribe(() => {
          reconcilePublications();
          const next = awaitingSnapshot ? '' : currentSourceKey();
          if (!next) { sourceKey = ''; return; }
          if (next === sourceKey) return;
          sourceKey = next;
          scheduleRefresh(get().state.status === 'renewing' ? 0 : 1000);
        });
        unsubscribe = () => { stopSource(); stopReadiness(); stopRemoval(); stopFindings(); };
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
        stopMetrics();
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
        metrics.reset();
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
export const awaitsPublication = ({ publicationStatus }: AnalyticsStoreState) => ['pending', 'renewing'].includes(publicationStatus);

export function setAnalyticsStoryState(state: AnalyticsReadState): () => void {
  if (!import.meta.env.DEV) return () => undefined;
  const previous = analyticsStore.getState();
  analyticsStore.setState({ state });
  return () => analyticsStore.setState({ state: previous.state });
}
