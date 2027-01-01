import { useLayoutEffect } from 'react';
import { createStore, useStore } from 'zustand';

import { useCovered } from '../components/ui/Covered';
import type { FreshnessPresentation } from '../utils/freshnessPresentation';

export interface PageStatus {
  label: string;
  /** What the details of the status add. */
  sentence: string;
  /** The page does by itself what the status says. Otherwise it needs attention. */
  waiting: boolean;
}

/** Leaves the header without a status, because the page itself says what is wrong. */
export const quiet: PageStatus = { label: '', sentence: '', waiting: true };

// A page and its parts can each have one. Each ends only its own.
const open = createStore<FreshnessPresentation[]>(() => []);

/** The one of these statuses that the header shows. A failure comes before work that goes on by itself,
 * and a part that says by itself what is wrong leaves the header to the others. */
const headerStatus = (statuses: FreshnessPresentation[]) =>
  statuses.findLast(({ icon }) => icon === 'dot') ?? statuses.findLast(({ label }) => label) ?? statuses.at(-1) ?? null;

/** The status of the page that is open. The header shows it before the status of the messages. */
export const useShownPageStatus = () => useStore(open, headerStatus);

/** Shows a status of this page in the header until the page closes. Null leaves the status of the messages there.
 * A covered part has none. */
export function usePageStatus(status: PageStatus | null) {
  const { label, sentence, waiting } = status ?? quiet;
  const shown = !useCovered() && status !== null;
  useLayoutEffect(() => {
    if (!shown) return;
    const own: FreshnessPresentation = { label, title: label.replace('…', ''), sentence,
      icon: waiting ? 'ring' : 'dot', tone: waiting ? 'unknown' : 'attention' };
    open.setState(statuses => [...statuses, own], true);
    return () => open.setState(statuses => statuses.filter(status => status !== own), true);
  }, [shown, label, sentence, waiting]);
}
