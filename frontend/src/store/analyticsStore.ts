import { createStore, type StoreApi, useStore } from 'zustand';

import { bridgeTransportStore, isAway, type BridgeTransportState, type BridgeTransportStore } from './transportStore';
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
  let live = false;
  let following = false;
  let heads: BridgeTransportState['publications'];
  let metricsReady = false;
  const metrics = new ResultRead('analytics', source);
  const reports = new ResultRead('findings', source);
  let unsubscribe: (() => void) | null = null;
  let refreshTimer: ReturnType<typeof setTimeout> | null = null;
  let pendingInvalidation = false;
  const waiting = (store: 'analytics' | 'findings' = 'analytics') => {
    const state = readiness()?.[store];
    return state === 'starting' || state === 'unavailable';
  };
  let pendingDelay = 1000;
  let sourceKey = '';
  // A page that isn't told of new results reads them when its messages change.
  const currentSourceKey = () => {
    const value = source.getState();
    return value.connection === 'connected' && !value.publications && value.viewRevision !== null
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
          const heard = told();
          const counted = covers(heard, range);
          // The connection says when the range can be answered, so nothing asks again until then.
          if (counted) metrics.failed(error, refresh);
          else metrics.reset();
          set({ dateRange: client.days ? range : dateRange, state: { status: 'building', isRefreshing: false, message,
            ...(kept && priorStatus && (counted || !heard?.counting) ? { data: kept, previousStatus: priorStatus } : { data: null, previousStatus: null,
              days: client.days, counting: heard?.counting ?? (last.status === 'building' && !last.data ? last.counting : null) }) } });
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
        else if (get().state.isRefreshing) {
          const repeating = !isAway(source.getState());
          set({ state: kept && priorStatus
            ? { status: priorStatus, data: kept, isRefreshing: repeating, repeating, message: state.message } : loadingState() });
        }
      } finally {
        if (sequence === requestSequence) {
          activeRequest = null;
          if (pendingInvalidation) scheduleRefresh(pendingDelay);
        }
      }
    };

    const refreshFindings = async () => {
      const account = source.getState().creatorAccountId;
      if (!active || !account || !following) return;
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

    // The account and the sign-in whose results these are. They outlive a lost connection.
    let account = source.getState().creatorAccountId;
    let rangeAccount = account;
    let signIn = '';
    const drop = () => {
      metrics.reset();
      reports.reset();
      if (refreshTimer !== null) clearTimeout(refreshTimer);
      refreshTimer = null;
      pendingInvalidation = false;
      pendingDelay = 1000;
      sourceKey = '';
      reportRead?.abort();
      reportRead = null;
      metricsReady = reportPending = following = live = false;
      heads = undefined;
      invalidate();
      set({ state: loadingState(), publication: null, publicationStatus: 'pending', publicationFailed: false, diskFull: false });
    };
    const takeCounting = () => {
      const { state } = get();
      const days = told()?.counting;
      // At the end the counted days stay until the answer that completes them.
      set({ diskFull: Boolean(source.getState().publications?.disk_full),
        ...(days && state.status === 'building' && !state.data ? { state: { ...state, counting: days } } : {}) });
    };
    const readReport = () => {
      if (reportRead || waiting('findings')) reportPending = true;
      else void refreshFindings();
    };
    // Without a connection nothing changes here. The next one tells what is new since the last.
    const follow = () => {
      const value = source.getState();
      const { creatorAccountId, session, publications } = value;
      const next = session ? JSON.stringify([session.binding, session.bridge_session_id]) : '';
      if (account !== creatorAccountId || signIn && next !== signIn) drop();
      account = creatorAccountId;
      signIn = next;
      if (account) {
        if (rangeAccount && rangeAccount !== account) set({ dateRange: null });
        rangeAccount = account;
      }
      const returned = !live;
      live = Boolean(account) && value.connection === 'connected';
      if (!live) return;
      const previous = heads;
      heads = publications;
      const first = !following;
      following = true;
      if (returned) {
        takeCounting();
        if (first || reportPending || !get().publication && !reportRead) readReport();
        if (!get().state.data && !activeRequest) scheduleRefresh(0);
      }
      if (first || !heads || previous === heads) return;
      takeCounting();
      const { state, dateRange } = get();
      // The days of a range move on with the clock, so it can be complete without a difference between two frames.
      const complete = state.status === 'building' && !state.data && covers(told(), dateRange ?? lastMonth);
      if (complete || heads.metrics && previous?.metrics !== heads.metrics) {
        // A commit notification supersedes the delayed safety read. Coalesce
        // events during a read into exactly one following authoritative read.
        if (refreshTimer !== null) clearTimeout(refreshTimer);
        refreshTimer = null;
        scheduleRefresh(0);
      }
      if (previous?.findings !== heads.findings) readReport();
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
          follow();
          const next = currentSourceKey();
          if (!next) { sourceKey = ''; return; }
          if (next === sourceKey) return;
          sourceKey = next;
          scheduleRefresh(get().state.status === 'renewing' ? 0 : 1000);
        });
        unsubscribe = () => { stopSource(); stopReadiness(); stopRemoval(); stopFindings(); };
        set({ state: loadingState() });
        const read = refresh();
        follow();
        await read;
      },
      deactivate() {
        active = false;
        unsubscribe?.(); unsubscribe = null;
        signIn = '';
        drop();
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
