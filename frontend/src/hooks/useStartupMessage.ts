import { useCallback, useEffect, useLayoutEffect, useState, useSyncExternalStore } from 'react';

import type { EvidenceContext, QuestionEvidence } from '../analytics/questionContract';
import { startingLine, stepCopy, type Failure, type Startup } from '../services/startupCopy';
import { namedStep, onResultsRemoved, readiness, removedAfter, resultVersion, subscribeReadiness, subscribeSteps, type Store } from '../services/startupReadiness';
import type { FindingsState, FindingsStore } from '../store/findingsStore';
import type { LiteralsState, LiteralsStore } from '../store/literalsStore';
import { fingerprint } from '../utils/fingerprint';

type Surface = keyof typeof startingLine;

export function useStartupState(store: Store) {
  return useSyncExternalStore(subscribeReadiness, readiness)?.[store];
}

/** Tells for each conversation whether its text, read after `known` removals, can be from before a newer one. */
export function useOutdated(known: number | undefined) {
  const newest = useSyncExternalStore(subscribeReadiness, readiness);
  const removed = newest?.removals === undefined ? {} : removedAfter(known, newest);
  // Without names, a removal can concern every conversation.
  return (conversation: string) => !removed || conversation in removed;
}

export function useRetrying() {
  return useSyncExternalStore(subscribeReadiness, readiness)?.retrying === true;
}

const stores: Record<Surface, Store> = { inbox: 'inbox', conversations: 'inbox', dashboard: 'inbox',
  analytics: 'analytics', questions: 'analytics', topics: 'findings', report: 'findings' };

// The program prepares the analytics and the report again by itself. An inbox that didn't open needs a new start.
function useFailedStart(surface: Surface): Failure {
  const repeats = useRetrying() && stores[surface] !== 'inbox';
  return { missing: surface, recovery: repeats ? 'repeats' : 'restart' };
}

// The line for a longer step of the start, in place of the general one.
function useStepLine(store: Store) {
  return stepCopy(useSyncExternalStore(subscribeSteps, () => namedStep(store)));
}

export function useStartupMessage(surface: Surface, renewing = false): Startup | null {
  const store = stores[surface];
  const state = useStartupState(store);
  const step = useStepLine(store);
  const failure = useFailedStart(surface);
  if (state === 'starting' && !renewing) return step ?? startingLine[surface];
  return state === 'unavailable' ? failure : null;
}

// Only a surface that already displayed results reserves their space. The results of one fan pass the fan's conversations.
export function useSavedResults(surface: 'analytics' | 'topics' | 'questions' | 'report', shown: boolean, pending: boolean,
  kind: 'metrics' | 'findings' = stores[surface] === 'analytics' ? 'metrics' : 'findings', conversations?: readonly string[]) {
  const store = conversations ? 'fan' : kind === 'metrics' ? 'analytics' : 'findings';
  const state = useStartupState(store);
  const step = useStepLine(store);
  const failure = useFailedStart(surface);
  const version = useSyncExternalStore(subscribeReadiness, () => resultVersion(kind, conversations));
  const [last, setLast] = useState<number | null>(null);
  const blocked = state === 'starting' || state === 'unavailable';
  if (!blocked && shown && last !== version) setLast(version);
  const renewing = state !== 'unavailable' && last !== null && (blocked || (pending && last !== version));
  const startup: Startup | null = !blocked || renewing ? null : state === 'unavailable' ? failure : step ?? startingLine[surface];
  return { version, blocked, renewing, startup, shownBefore: last !== null };
}

// A short gap stays silent. The words come after 2 seconds.
export function useLongGap(renewing: boolean) {
  const [long, setLong] = useState(false);
  useEffect(() => {
    if (!renewing) return;
    const timer = setTimeout(() => setLong(true), 2000);
    return () => { clearTimeout(timer); setLong(false); };
  }, [renewing]);
  return renewing && long;
}

// The aria-live value of a region that stays mounted. A renewal brings the same text back without reading it out again.
export function useQuietReturn(renewing: boolean, text: string | null) {
  const key = renewing || !text ? null : fingerprint(text);
  const [last, setLast] = useState({ key, away: false, quiet: false });
  if (renewing ? !last.away : last.away || key !== last.key) {
    setLast({ key: renewing ? last.key : key, away: renewing, quiet: !renewing && last.away && key === last.key });
  }
  return last.quiet ? 'off' : 'polite';
}

export function useReportReset(clear: () => void, conversations?: () => readonly string[]) {
  useLayoutEffect(() => onResultsRemoved('findings', clear, conversations));
}

type Quote = { source: EvidenceContext | null; sourceLoading?: boolean };
type Choice = { id: string; conversation: string; span?: QuestionEvidence['span']; page?: string; verified?: Quote };

// A publication may retain the verified quote. A removal keeps only the selection.
export function useRenewedSource(state: Quote | null, page: string | undefined, waiting: boolean,
  open: (matches: (ref: QuestionEvidence) => boolean, choice: Choice) => void, conversations?: () => readonly string[]) {
  const [choice, set] = useState<Choice | null>(null);
  const withdraw = useCallback(() => set(last => last && { id: last.id, conversation: last.conversation, span: last.span }), []);
  useReportReset(withdraw, conversations);
  const due = choice && (!choice.page || choice.page !== page);
  const source = state?.source;
  useLayoutEffect(() => {
    if (waiting) return;
    if (choice && due) {
      if (page) open(ref => ref.message_ref === choice.id && ref.conversation_ref === choice.conversation, choice);
      set(page ? { ...choice, page } : null);
    } else if (source && page) {
      if (source !== choice?.verified?.source)
        set({ id: source.reference.message_ref, conversation: source.reference.conversation_ref, span: source.reference.span, page,
          verified: { source } });
    } else if (choice && !state?.sourceLoading) set(null);
  });
  const held = waiting || due || state?.sourceLoading ? choice?.verified : null;
  return {
    display: { source: source ?? held?.source ?? null,
      sourceLoading: !held && Boolean(due || state?.sourceLoading) },
    defer: (ref: QuestionEvidence) => set({ id: ref.message_ref, conversation: ref.conversation_ref, span: ref.span }),
    cancel: () => set(null),
    withdraw,
  };
}

export function useFindingSource(state: FindingsState | LiteralsState, actions: FindingsStore['actions'] | LiteralsStore['actions'],
  waiting: boolean) {
  const result = state.result;
  const dialog = useRenewedSource(state, result?.publication.publication_id, waiting, (matchesMessage, { span }) => {
    const matches = result?.evidence_page.items.filter(item => matchesMessage(item.reference));
    const item = matches?.find(entry => entry.reference.span?.start === span?.start) ?? matches?.[0];
    if (item) void actions.openSource(item.reference);
  });
  // A message that was chosen during a refresh opens with its result, so a failed refresh doesn't leave it loading.
  const stalled = waiting && state.status === 'error' && dialog.display.sourceLoading;
  return { state: { ...state, ...dialog.display, ...(stalled && { sourceLoading: false, sourceFailure: state.failure && { missing: 'message' as const, ...state.failure } }) }, actions: { ...actions,
    openSource: async (ref: QuestionEvidence) => waiting ? dialog.defer(ref) : actions.openSource(ref),
    closeSource: () => { dialog.cancel(); actions.closeSource(); },
  } };
}

// Keep only the choice of layout while the values are absent.
export function useResultLayout<T extends boolean | string>(layout: T | null, initial: T) {
  const [last, setLast] = useState(initial);
  if (layout !== null && layout !== last) setLast(layout);
  return layout ?? last;
}
