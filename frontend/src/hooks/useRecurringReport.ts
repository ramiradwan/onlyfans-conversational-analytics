import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';

import { findingsBaseline } from '../analytics';
import { expectedAccountRef } from '../analytics/questionContract';
import { createRecurringMentionsClient, type PaidInsightsCapability, type RecurringMentionsClient, type RecurringReport } from '../analytics/recurringMentions';
import { readRecurringProgress, type ProgressRead } from '../analytics/recurringProgress';
import { ReadingRate } from '../analytics/recurringReadingRate';
import { useAnalyticsStore } from '../store/analyticsStore';
import { textAnalysisScopeKey, textAnalysisScopeReady } from '../store/textAnalysisExecutionStore';
import { bridgeTransportStore } from '../store/transportStore';
import { useUserRole } from '../store/userStore';

export function useRecurringAccess() {
  const account = useSyncExternalStore(bridgeTransportStore.subscribe, () => bridgeTransportStore.getState().creatorAccountId);
  const role = useUserRole();
  const currentScope = () => textAnalysisScopeKey(bridgeTransportStore.getState(), role, account);
  const scope = useSyncExternalStore(bridgeTransportStore.subscribe, currentScope, currentScope);
  const client = useMemo(() => createRecurringMentionsClient(), []);
  const [revision, setRevision] = useState(0);
  const checkAccess = useCallback(() => setRevision(value => value + 1), []);
  const [pilot, setPilot] = useState<{ scope: string; value: PaidInsightsCapability | null } | null>(null);
  useEffect(() => {
    if (!textAnalysisScopeReady(bridgeTransportStore.getState(), role, account)) return;
    const controller = new AbortController();
    void client.capability(controller.signal).then(value => {
      if (!controller.signal.aborted) setPilot({ scope, value });
    }).catch(() => {
      if (!controller.signal.aborted) setPilot(previous => previous?.scope === scope && previous.value
        ? { scope, value: { ...previous.value, can_acquire_preview: false, can_preview: false, can_purchase: false, can_process: false } }
        : { scope, value: null });
    });
    return () => controller.abort();
  }, [account, client, revision, role, scope]);
  return { account, scope, client, access: pilot?.scope === scope ? pilot.value : null, checkAccess };
}

export function useFindingsBaseline() {
  const state = useAnalyticsStore(store => store.state);
  const range = useAnalyticsStore(store => store.dateRange);
  return useMemo(() => (state.status === 'model' || state.status === 'baseline') && !state.isRefreshing
    ? findingsBaseline(state.data, range) : null, [state, range]);
}

type Observation = { key: string; read: ProgressRead; minutes: number | null; lostEstimate: boolean };
// Preserve the measured rate when moving between Overview and the report in this session.
let activeRate: { scope: string; rate: ReadingRate } | null = null;
export function useRecurringReport(account: string, scope: string, profile: string,
  client: RecurringMentionsClient, onDenied: () => void, includeEarlyRows = true) {
  const baseline = useFindingsBaseline();
  const key = JSON.stringify([scope, profile]);
  const [observed, setObserved] = useState<Observation | null>(null);
  const latest = useRef<Observation | null>(null);
  const wake = useRef<(() => void) | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    const ref = expectedAccountRef(account);
    if (activeRate?.scope !== key) activeRate = { scope: key, rate: new ReadingRate() };
    const rate = activeRate.rate;
    let timer: ReturnType<typeof setTimeout>;
    let fetching = false;
    let again = false;
    let failures = 0;
    async function poll() {
      if (fetching || controller.signal.aborted) return;
      fetching = true;
      let read: ProgressRead;
      try {
        read = await readRecurringProgress(await ref, profile, controller.signal);
      } catch {
        read = { kind: 'error' };
      }
      if (controller.signal.aborted) return;
      failures = read.kind === 'error' ? failures + 1 : 0;
      const current = read.kind === 'current' ? read.value : null;
      const prior = latest.current?.key === key && latest.current.read.kind === 'current' ? latest.current : null;
      // A failed read keeps the last verified progress for this scope. Without it, a failure shows from the
      // third in a row, so a routine unavailable read is retried before it is reported.
      if (read.kind !== 'error' || (!prior && failures >= 3)) {
        latest.current = { key, read, ...rate.observe(current, Date.now()) };
        setObserved(latest.current);
      }
      fetching = false;
      if (read.kind === 'denied') { onDenied(); return; }
      timer = setTimeout(() => { void poll(); }, again ? 0 : failures > 0 && failures < 3 ? 1000 : current?.running ? 3000 : 8000);
      again = false;
    }
    wake.current = () => {
      if (fetching) { again = true; return; }
      clearTimeout(timer);
      void poll();
    };
    void poll();
    return () => { controller.abort(); clearTimeout(timer); wake.current = null; };
  }, [account, key, profile, onDenied]);
  const generation = baseline?.projection_generation;
  const previousGeneration = useRef(generation);
  useEffect(() => {
    if (generation !== undefined && generation !== previousGeneration.current) wake.current?.();
    previousGeneration.current = generation;
  }, [generation]);
  const value = observed?.key === key ? observed : null;
  const current = value?.read.kind === 'current' ? value.read.value : null;
  // A published phrase and its quote must belong to this enrollment and the
  // same saved sources as the scan. Discovering or settling work grants no row.
  const settled = current?.scan_complete && !current.pending && !current.running
    && current.notification_revision === current.acknowledged_revision;
  const source = current && (includeEarlyRows || settled) && baseline?.source_revision === current.source_revision ? baseline : null;
  const pageKey = source && current ? JSON.stringify([key, current.enrollment_id, source.account_ref,
    source.projection_generation, source.projection_digest, current.acknowledged_revision]) : null;
  const [first, setFirst] = useState<{ key: string; page: RecurringReport } | null>(null);
  useEffect(() => {
    if (!source || !pageKey) { setFirst(null); return; }
    const controller = new AbortController();
    void (async () => {
      if (await expectedAccountRef(account) !== source.account_ref || controller.signal.aborted) return;
      const page = await client.report({ baseline: source, phraseId: null, normalization: null,
        rowOffset: 0, evidenceOffset: 0, limit: 20 }, controller.signal);
      if (!controller.signal.aborted && page.availability === 'available') setFirst({ key: pageKey, page });
    })().catch(() => { if (!controller.signal.aborted) setFirst(null); });
    return () => controller.abort();
  }, [account, client, pageKey, source]);
  const page = pageKey && first?.key === pageKey ? first.page : null;
  const coverage = page?.coverage;
  const complete = Boolean(current && settled && coverage?.scan_complete
    && coverage.eligible_messages === current.discovered && coverage.complete_messages === current.assessed
    && coverage.partial_messages === current.partly_read && coverage.pending_messages === 0);
  return { baseline, current, page, pageKey, complete, kind: value?.read.kind, minutes: value?.minutes ?? null,
    lostEstimate: value?.lostEstimate ?? false, retry: () => wake.current?.() };
}
