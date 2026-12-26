import { useSyncExternalStore } from 'react';

import { bridgeTransportStore, isInterrupted, type BridgeTransportStore } from '../store/transportStore';

/** Controls that need the program wait while the header says that the connection is lost. */
export function useInterrupted(transport: Pick<BridgeTransportStore, 'getState' | 'subscribe'> = bridgeTransportStore) {
  const read = () => isInterrupted(transport.getState());
  return useSyncExternalStore(transport.subscribe, read, read);
}
