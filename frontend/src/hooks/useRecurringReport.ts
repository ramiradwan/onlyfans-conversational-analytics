import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';

import { findingsScope } from '../analytics';
import { expectedAccountRef } from '../analytics/questionContract';
import { createRecurringMentionsClient, type PaidInsightsCapability, type RecurringMentionsClient, type RecurringReport } from '../analytics/recurringMentions';
import { readRecurringProgress, type ProgressRead } from '../analytics/recurringProgress';
import { ReadingRate } from '../analytics/recurringReadingRate';
import { analyticsDeadline } from '../services/startupReadiness';
import { analyticsStoreActions, useAnalyticsStore } from '../store/analyticsStore';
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
  useEffect(() => {
    const onReturn = () => { if (!document.hidden) checkAccess(); };
    window.addEventListener('focus', onReturn);
    document.addEventListener('visibilitychange', onReturn);
    return () => {
      window.removeEventListener('focus', onReturn);
      document.removeEventListener('visibilitychange', onReturn);
    };
  }, [checkAccess]);
  const [pilot, setPilot] = useState<{ scope: string; value: PaidInsightsCapability | null; uncertain?: boolean } | null>(null);
  useEffect(() => {
    if (!textAnalysisScopeReady(bridgeTransportStore.getState(), role, account)) return;
    const controller = new AbortController();
    void client.capability(controller.signal).then(value => {
      if (!controller.signal.aborted) setPilot({ scope, value });
    }).catch(() => {
      if (!controller.signal.aborted) setPilot(previous => ({
        scope, value: previous?.scope === scope ? previous.value : null, uncertain: true,
      }));
    });
    return () => controller.abort();
  }, [account, client, revision, role, scope]);
  const current = pilot?.scope === scope ? pilot : null;
  return { account, scope, client, access: current?.value ?? null, checkAccess, uncertain: current?.uncertain };
}

export function useFindingsScope() {
  const publication = useAnalyticsStore(store => store.publication);
  const range = useAnalyticsStore(store => store.dateRange);
  return useMemo(() => publication ? findingsScope(publication, range) : null, [publication, range]);
}

type Observation = { key: string; read: ProgressRead; minutes: number | null; lostEstimate: boolean };
// Preserve the measured rate when moving between Overview and the report in this session.
let activeRate: { scope: string; rate: ReadingRate } | null = null;
export function useRecurringReport(account: string, scope: string, profile: string,
  client: RecurringMentionsClient, onDenied: () => void, includeEarlyRows = true) {
  const baseline = useFindingsScope();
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
  const publicationId = baseline?.publication_id;
  const previousPublication = useRef(publicationId);
  useEffect(() => {
    if (publicationId && publicationId !== previousPublication.current) wake.current?.();
    previousPublication.current = publicationId;
  }, [publicationId]);
  const value = observed?.key === key ? observed : null;
  const current = value?.read.kind === 'current' ? value.read.value : null;
  // A published phrase and its quote must belong to this enrollment and the
  // same saved sources as the scan. Discovering or settling work grants no row.
  const settled = current?.scan_complete && !current.pending && !current.running
    && current.current_publication_id !== null && current.current_publication_id === publicationId;
  useEffect(() => {
    if (current?.current_publication_id && current.current_publication_id !== publicationId) {
      void analyticsStoreActions.refreshFindings();
    }
  }, [current, publicationId]);
  const source = current && (includeEarlyRows || settled) && baseline?.source_revision === current.source_revision
    && baseline.profile_sha256 === 'sha256:' + profile && baseline.account_ref === current.account_ref ? baseline : null;
  const pageKey = source && current ? JSON.stringify([key, current.enrollment_id, source.account_ref, source.publication_id]) : null;
  const [first, setFirst] = useState<{ key: string; page: RecurringReport } | null>(null);
  const retryPage = useRef<(() => void) | null>(null);
  useEffect(() => {
    if (!source || !pageKey) { setFirst(null); return; }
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
        if (!controller.signal.aborted) { setFirst(null); retryPage.current = load; }
      };
      const cancelDeadline = analyticsDeadline(failed);
      controller.signal.addEventListener('abort', cancel, { once: true });
      void (async () => {
        if (await expectedAccountRef(account) !== source.account_ref || controller.signal.aborted) return;
        attempt.signal.throwIfAborted();
        const page = await client.report({ baseline: source, subjectId: null, normalization: null,
          rowCursor: null, evidenceCursor: null, limit: 20 }, attempt.signal);
        attempt.signal.throwIfAborted();
        if (page.availability === 'available') setFirst({ key: pageKey, page });
        else retryPage.current = load;
      })().catch(failed).finally(finish);
    };
    load();
    return () => { retryPage.current = null; controller.abort(); };
  }, [account, client, pageKey, source]);
  useEffect(() => {
    if (value?.read.kind === 'current') retryPage.current?.();
  }, [value]);
  const page = pageKey && first?.key === pageKey ? first.page : null;
  const coverage = page?.coverage;
  const complete = Boolean(current && settled && coverage?.scan_complete
    && coverage.eligible_messages === current.discovered && coverage.complete_messages === current.assessed
    && coverage.partial_messages === current.partly_read && coverage.pending_messages === 0);
  return { baseline, current, page, pageKey, complete, kind: value?.read.kind, minutes: value?.minutes ?? null,
    lostEstimate: value?.lostEstimate ?? false, retry: () => wake.current?.() };
}
