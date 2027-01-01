import { useSyncExternalStore } from 'react';

import { bridgeTransportStore, isInterrupted, isLive, type BridgeTransportStore } from '../store/transportStore';
import { connectionGrace } from '../utils/connectionGrace';

type Transport = Pick<BridgeTransportStore, 'getState' | 'subscribe'>;

export function useResultsConnection(transport: Transport = bridgeTransportStore) {
  const read = () => {
    const current = transport.getState();
    if (current.protocolError?.fatal && !current.protocolError.retryable) return 'failed';
    return isLive(current) ? 'ready' : 'waiting';
  };
  return useSyncExternalStore(transport.subscribe, read, read);
}

/** Controls that need the program wait while the header says that the connection is lost. */
export function useInterrupted(transport: Transport = bridgeTransportStore) {
  const read = () => isInterrupted(transport.getState());
  return useSyncExternalStore(transport.subscribe, read, read);
}

const outOfReach = () => connectionGrace.getSnapshot() === 'interrupted' && bridgeTransportStore.getState().connection !== 'connected';
const subscribe = (listener: () => void) => {
  const ends = [connectionGrace.subscribe(listener), bridgeTransportStore.subscribe(listener)];
  return () => ends.forEach(end => end());
};
/** The header says that the whole program is away, so nothing more is coming to any page. */
export const useOutOfReach = () => useSyncExternalStore(subscribe, outOfReach);
