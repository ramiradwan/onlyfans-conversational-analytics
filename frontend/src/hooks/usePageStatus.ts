import { useLayoutEffect } from 'react';
import { createStore, useStore } from 'zustand';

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

const open = createStore<FreshnessPresentation | null>(() => null);

/** The status of the page that is open. The header shows it before the status of the messages. */
export const useShownPageStatus = () => useStore(open);

/** Shows a status of this page in the header until the page closes. Null leaves the status of the messages there. */
export function usePageStatus(status: PageStatus | null) {
  const { label, sentence, waiting } = status ?? quiet;
  const shown = status !== null;
  useLayoutEffect(() => {
    if (!shown) return;
    open.setState({ label, title: label.replace('…', ''), sentence,
      icon: waiting ? 'ring' : 'dot', tone: waiting ? 'unknown' : 'attention' }, true);
    return () => open.setState(null, true);
  }, [shown, label, sentence, waiting]);
}
