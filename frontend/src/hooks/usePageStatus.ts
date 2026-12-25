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

const open = createStore<FreshnessPresentation | null>(() => null);
const nothing: PageStatus = { label: '', sentence: '', waiting: false };

/** The status of the page that is open. The header shows it before the status of the messages. */
export const useShownPageStatus = () => useStore(open);

/** Shows a status of this page in the header until the page closes. */
export function usePageStatus(status: PageStatus | null) {
  const { label, sentence, waiting } = status ?? nothing;
  useLayoutEffect(() => {
    if (!label) return;
    open.setState({ label, title: label.replace('…', ''), sentence,
      icon: waiting ? 'ring' : 'dot', tone: waiting ? 'unknown' : 'attention' }, true);
    return () => open.setState(null, true);
  }, [label, sentence, waiting]);
}
