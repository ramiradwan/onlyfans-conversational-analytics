import { createStore, type StoreApi, useStore } from 'zustand';

import { bridgeTransportStore, type BridgeTransportState, type BridgeTransportStore } from './transportStore';
import {
  AnalyticsClientError,
  adaptAnalyticsReadModel,
  allTime,
  classifyAnalyticsModel,
  fetchAnalyticsUpdate,
  lastMonth,
  rangeDates,
  readFindingsPublication, samePublication, type FindingsPublication,
  type AnalyticsDateRange,
  type AnalyticsFrameStatus,
  type AnalyticsReadModel,
  type AnalyticsReadState,
  type AnalyticsRecovery,
} from '../analytics';
import { ResultRead } from './resultRead';
import { FindingsClientError } from '../analytics/findingsClient';
import { keepsTrying } from '../services/startupCopy';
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
  /** Null until the first answer says whether there are messages in the last 30 days. */
  dateRange: AnalyticsDateRange | null;
  /** New messages can't be counted until there is space on the disk. */
  diskFull: boolean;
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
  const { startDate, endDate } = rangeDates(range);
  return !startDate || !endDate || startDate <= endDate;
}

/** Whether a range can be answered as far as the connection has told. A page that is told nothing has to ask. */
function covers(heads: BridgeTransportState['publications'], range: AnalyticsDateRange): boolean {
  if (!heads?.counting) return !heads || Boolean(heads.metrics);
  const { startDate } = rangeDates(range);
  return Boolean(startDate && heads.counting.counted_from && heads.counting.counted_from.slice(0, 10) <= startDate);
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
    // What the connection said last. A count from before a removal doesn't say what can be answered now.
    const told = () => {
      const { publications } = source.getState();
      const old = publications?.counting && publications.counting.removals < (readiness()?.removals ?? 0);
      return old ? { findings: publications.findings } : publications;
    };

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

    // Without messages in the last 30 days, Analytics opens on all of them. Nothing has been shown before that.
    const openAllTime = () => {
      set({ dateRange: allTime });
      return refresh();
    };

    const refresh = async (): Promise<void> => {
      if (!active) return;
      const { state, dateRange } = get();
      const range = dateRange ?? lastMonth;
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
        else if (state.status !== 'renewing' && state.status !== 'building') set({ state: loadingState() });
      }
      try {
        const update = await metrics.run(controller, () => fetchUpdate({ range, signal: controller.signal }));
        if (!current()) return;
        const model = adaptAnalyticsReadModel(update, range);
        if (!dateRange && !model.sentimentTrend.length) return openAllTime();
        const status = classifyAnalyticsModel(model);
        metrics.reset();
        metricsReady = true;
        set({
          dateRange: range,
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
        const message = client?.message ?? keepsTrying;
        // Results of other dates don't stay under the chosen ones.
        const kept = priorData?.range === range ? priorData : null;
        if (client?.availability === 'building') {
          if (!dateRange && client.days?.length === 0) return openAllTime();
          const last = get().state;
          const heads = told();
          const counted = covers(heads, range);
          // The connection says when the range can be answered, so nothing asks again until then.
          if (counted) metrics.failed(error, refresh);
          else metrics.reset();
          set({ dateRange: client.days ? range : dateRange, state: { status: 'building', isRefreshing: false, message,
            ...(kept && priorStatus && (counted || !heads?.counting) ? { data: kept, previousStatus: priorStatus } : { data: null, previousStatus: null,
              days: client.days, counting: heads?.counting ?? (last.status === 'building' && !last.data ? last.counting : null) }) } });
          return;
        }
        const denied = client?.status === 401 || client?.status === 403;
        const show = (recovery: AnalyticsRecovery, text: string | null) => set({ state: { status: 'error', data: denied ? null : kept,
          previousStatus: denied || !kept ? null : priorStatus, isRefreshing: false, message: text, recovery } });
        if (client?.status === 404) {
          metrics.reset();
          set({ state: { status: 'unavailable', data: null, isRefreshing: false, message } });
        } else if (!metrics.failed(error, refresh, () => show('repeats', kept ? keepsTrying : message))) {
          // A refusal stays the same, but an answer that couldn't be read may be a better one the next time.
          if (client) show('none', message);
          else show('retry', null);
        }
        else if (get().state.isRefreshing) set({ state: kept && priorStatus
          ? { status: priorStatus, data: kept, isRefreshing: false, message: state.message } : loadingState() });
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
      if (!keepPublication) set({ publication: null, publicationStatus: 'pending', publicationFailed: false, diskFull: false });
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
    let rangeAccount = frameAccount;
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
      if (frameAccount) {
        if (rangeAccount && rangeAccount !== frameAccount) set({ dateRange: null });
        rangeAccount = frameAccount;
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
      const takeCounting = () => {
        const { state } = get();
        const days = told()?.counting;
        // At the end the counted days stay until the answer that completes them.
        set({ diskFull: Boolean(source.getState().publications?.disk_full),
          ...(days && state.status === 'building' && !state.data ? { state: { ...state, counting: days } } : {}) });
      };
      let last = value.publications;
      takeCounting();
      closePublications = source.subscribe(() => {
        const heads = source.getState().publications;
        if (!heads || last === heads) return;
        const previous = last;
        last = heads;
        takeCounting();
        const { state, dateRange } = get();
        // The days of a range move on with the clock, so it can be complete without a difference between two frames.
        const complete = state.status === 'building' && !state.data && covers(told(), dateRange ?? lastMonth);
        if (complete || heads.metrics && previous?.metrics !== heads.metrics) readPublication();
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
          if (get().state.data || get().state.status === 'building') {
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
              recovery: 'none',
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
      dateRange: null,
      diskFull: false,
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
