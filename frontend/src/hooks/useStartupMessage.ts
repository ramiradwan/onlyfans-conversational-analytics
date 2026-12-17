import { useSyncExternalStore } from 'react';

import { startupCopy } from '../services/startupCopy';
import { readiness, subscribeReadiness } from '../services/startupReadiness';

export function useStartupState(store: 'analytics' | 'inbox') {
  return useSyncExternalStore(subscribeReadiness, readiness)?.[store];
}

export function useStartupMessage(surface: keyof typeof startupCopy) {
  const state = useStartupState(surface === 'inbox' ? 'inbox' : 'analytics');
  return state === 'starting' || state === 'unavailable' ? startupCopy[surface][state] : null;
}
