import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';

import { useReportExpiry } from './useReportExpiry';
import { useReportReset, useSavedResults } from './useStartupMessage';
import { findingsScope, rangeDates } from '../analytics';
import { createCommittedRead, type Checkpoints } from './useCommittedRead';
import { expectedAccountRef } from '../analytics/questionContract';
import { createRecurringMentionsClient, type PaidInsightsCapability, type RecurringMentionsClient, type RecurringReport } from '../analytics/recurringMentions';
import { parseRecurringProgress, type ProgressRead } from '../analytics/recurringProgress';
import { ReadingRate } from '../analytics/recurringReadingRate';
import { analyticsDeadline, onResultsRemoved, ownRead, resultVersion } from '../services/startupReadiness';
import { websocketService } from '../services/websocketService';
import { analyticsStoreActions, awaitsPublication, useAnalyticsStore } from '../store/analyticsStore';
import { textAnalysisScopeKey, textAnalysisScopeReady } from '../store/textAnalysisExecutionStore';
import { bridgeTransportStore } from '../store/transportStore';
import { useUserRole } from '../store/userStore';

type Access = { access: PaidInsightsCapability | null; pending?: boolean; uncertain?: boolean };
const waiting: Access = { access: null, pending: true };
const entries = new WeakMap<Checkpoints, ReturnType<typeof reportAccess>>();

function reportAccess(store: Checkpoints, scope: string) {
  const client = createRecurringMentionsClient((...args) => globalThis.fetch(...args));
  const listeners = new Set<() => void>();
  let snapshot = waiting;
  const set = (next: Access) => {
    snapshot = next;
    listeners.forEach(listener => listener());
  };
  const entry = createCommittedRead(async signal => {
    const access = await client.capability(signal);
    return () => set({ access });
  }, () => set({ access: snapshot.access, uncertain: true }), store);
  const onReturn = () => { if (!document.hidden) entry.refresh(); };
  let stop: () => void;
  let channel: BroadcastChannel | undefined;
  return {
    scope, client, read: () => snapshot,
    checkAccess: entry.refresh,
    notify() { entry.refresh(); channel?.postMessage(null); },
    subscribe(listener: () => void) {
      listeners.add(listener);
      if (listeners.size === 1) {
        window.addEventListener('focus', onReturn);
        document.addEventListener('visibilitychange', onReturn);
        if (window.BroadcastChannel) {
          channel = new window.BroadcastChannel('report-access');
          channel.onmessage = entry.refresh;
        }
        stop = entry.subscribe();
      }
      return () => {
        listeners.delete(listener);
        if (listeners.size) return;
        stop();
        snapshot = waiting;
        channel?.close();
        channel = undefined;
        window.removeEventListener('focus', onReturn);
        document.removeEventListener('visibilitychange', onReturn);
      };
    },
  };
}

const inactive = () => () => {};
export function useRecurringAccess(store: Checkpoints = bridgeTransportStore, enabled = true): Access & {
  account: string | null; scope: string; client: RecurringMentionsClient; checkAccess(): void; notifyAccess?(): void;
} {
  const role = useUserRole();
  const current = () => {
    const state = store.getState();
    const account = enabled ? state.creatorAccountId ?? null : null;
    const { session } = state;
    if (session?.binding) return JSON.stringify([account, role, session.binding, session.bridge_session_id]);
    return JSON.stringify([textAnalysisScopeKey({ ...state, creatorAccountId: account }, role, account), state.bindingRevision]);
  };
  const scope = useSyncExternalStore(store.subscribe, current, current);
  const state = store.getState();
  const account = enabled ? state.creatorAccountId ?? null : null;
  let entry = entries.get(store);
  if (entry?.scope !== scope) {
    entry = reportAccess(store, scope);
    if (enabled) entries.set(store, entry);
  }
  const ready = textAnalysisScopeReady({ ...state, creatorAccountId: account }, role, account);
  const returning = Boolean(state.session?.binding && account && role === 'creator-ceo');
  const result = useSyncExternalStore(ready || returning ? entry.subscribe : inactive, entry.read, entry.read);
  return { account, scope, client: entry.client, checkAccess: entry.checkAccess, notifyAccess: entry.notify, ...result };
}

export function useFindingsScope() {
  const publication = useAnalyticsStore(store => store.publication);
  const { startDate, endDate } = rangeDates(useAnalyticsStore(store => store.dateRange));
  return useMemo(() => publication ? findingsScope(publication, { startDate, endDate }) : null, [publication, startDate, endDate]);
}

type Observation = { lost?: boolean; key: string; read: ProgressRead; minutes: number | null; lostEstimate: boolean };
// Preserve the measured rate when moving between Overview and the report in this session.
let activeRate: { scope: string; rate: ReadingRate } | null = null;
onResultsRemoved('findings', () => { activeRate = null; });
export function useRecurringReport(account: string, scope: string, profile: string,
  client: RecurringMentionsClient, onDenied: () => void, includeEarlyRows = true) {
  const baseline = useFindingsScope();
  const key = JSON.stringify([scope, profile]);
  const [observed, setObserved] = useState<Observation | null>(null);
  const latest = useRef<Observation | null>(null);
  const [first, setFirst] = useState<{ key: string; owner: string; baseline: NonNullable<typeof baseline>; page: RecurringReport } | null>(null);
  const retryPage = useRef<(() => void) | null>(null);
  const [restoreRows, setRestoreRows] = useState(false);
  const pending = useAnalyticsStore(awaitsPublication);
  const { version, blocked, renewing: waiting, startup } = useSavedResults('report',
    observed?.key === key && observed.read.kind === 'current', !observed);
  function reset() {
    if (first) setRestoreRows(true);
    latest.current = null;
    setObserved(null);
    setFirst(null);
    retryPage.current = null;
  }
  useReportReset(reset);
  useReportExpiry(first?.page.expires_at, () => {
    reset();
    void analyticsStoreActions.refreshFindings();
    websocketService.refreshReport();
  });
  useEffect(() => {
    if (blocked) return;
    const controller = new AbortController();
    const ref = expectedAccountRef(account);
    if (activeRate?.scope !== key) activeRate = { scope: key, rate: new ReadingRate() };
    const rate = activeRate.rate;
    let newest = 0;
    const stop = websocketService.watchReport(async sample => {
      if (sample.creator_account_id !== account) return;
      const arrival = ++newest;
      let read: ProgressRead;
      try {
        read = sample.status === 'current'
          ? { kind: 'current', value: parseRecurringProgress(sample.value, await ref, profile) }
          : { kind: sample.status };
      } catch { read = { kind: 'error' }; }
      if (controller.signal.aborted || newest !== arrival || version !== resultVersion('findings')) return;
      if (read.kind === 'error' && latest.current?.key === key && latest.current.read.kind === 'current') {
        // Keep the sample identity. A failed progress check must not request the page again.
        if (!latest.current.lost) setObserved(latest.current = { ...latest.current, lost: true });
        return;
      }
      const current = read.kind === 'current' ? read.value : null;
      latest.current = { key, read, ...rate.observe(current, Date.now()) };
      setObserved(latest.current);
      if (read.kind === 'denied') onDenied();
    });
    return () => { controller.abort(); stop(); };
  }, [account, key, profile, onDenied, version, blocked]);
  const publicationId = baseline?.publication_id;
  const previousPublication = useRef(publicationId);
  useEffect(() => {
    if (publicationId && publicationId !== previousPublication.current) websocketService.refreshReport();
    previousPublication.current = publicationId;
  }, [publicationId]);
  const value = observed?.key === key ? observed : null;
  const current = value?.read.kind === 'current' ? value.read.value : null;
  const settled = current?.scan_complete && baseline?.source_revision === current.source_revision && !current.pending && !current.running
    && current.current_publication_id !== null && current.current_publication_id === publicationId;
  useEffect(() => {
    if (current?.current_publication_id && current.current_publication_id !== publicationId) {
      void analyticsStoreActions.refreshFindings();
    }
  }, [current, publicationId]);
  const matches = current && baseline?.profile_sha256 === 'sha256:' + profile && baseline.account_ref === current.account_ref;
  const source = matches && (includeEarlyRows || settled) ? baseline : null;
  const owner = current && matches ? JSON.stringify([key, current.enrollment_id, current.account_ref]) : null;
  const pageKey = source && owner ? JSON.stringify([owner, source.publication_id]) : null;
  useEffect(() => {
    if (!owner) { setFirst(null); return; }
    if (!source || !pageKey) return;
    const controller = new AbortController();
    const load = () => {
      retryPage.current = null;
      const attempt = new AbortController();
      const finish = () => {
        cancelDeadline();
        controller.signal.removeEventListener('abort', cancel);
      };
      const cancel = () => {
        finish();
        attempt.abort();
      };
      const failed = () => {
        if (attempt.signal.aborted) return;
        cancel();
        setFirst(null);
        setRestoreRows(false);
        if (!controller.signal.aborted) retryPage.current = load;
      };
      const cancelDeadline = analyticsDeadline(failed, 'findings');
      controller.signal.addEventListener('abort', cancel, { once: true });
      void (async () => {
        if (await expectedAccountRef(account) !== source.account_ref || controller.signal.aborted) return;
        attempt.signal.throwIfAborted();
        const page = await client.report({ baseline: source, subjectId: null, normalization: null,
          rowCursor: null, evidenceCursor: null, limit: 20 }, ownRead(attempt.signal));
        attempt.signal.throwIfAborted();
        if (version !== resultVersion('findings')) return;
        if (page.availability === 'available' && (!page.expires_at || Date.parse(page.expires_at) > Date.now())) setFirst({ key: pageKey, owner, baseline: source, page });
        else failed();
      })().catch(failed).finally(finish);
    };
    load();
    return () => { retryPage.current = null; controller.abort(); };
  }, [account, client, owner, pageKey, source, version]);
  useEffect(() => {
    if (value?.read.kind === 'current') retryPage.current?.();
  }, [value?.read]);
  const visible = source && first && first.owner === owner && (includeEarlyRows || first.key === pageKey) ? first : null;
  const page = visible?.page ?? null;
  // A progress sample can arrive a frame before its rows. Keep the same
  // reservation until both reads have settled.
  const renewing = waiting || Boolean(restoreRows && current && !page && (source || pending && !baseline));
  if (restoreRows && !renewing) setRestoreRows(false);
  const coverage = page?.coverage;
  const complete = Boolean(current && settled && visible?.key === pageKey && coverage?.scan_complete
    && coverage.eligible_messages === current.discovered && coverage.complete_messages === current.assessed
    && coverage.partial_messages === current.partly_read && coverage.pending_messages === 0);
  return { renewing, replacing: Boolean(visible && visible.key !== pageKey), startup, baseline: value?.read.kind === 'invalidated' ? null : visible?.baseline ?? baseline, current, page, visibleKey: visible?.key ?? null, complete,
    progressLost: value?.lost, kind: value?.read.kind, minutes: value?.minutes ?? null,
    lostEstimate: value?.lostEstimate ?? false, retry: () => websocketService.refreshReport() };
}
