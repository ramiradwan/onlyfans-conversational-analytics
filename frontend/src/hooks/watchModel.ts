import { modelStatus, NlpDependenciesHttpError, type NlpDependencyStatus } from '../services/nlpDependenciesApi';
import { websocketService } from '../services/websocketService';
import { bridgeTransportStore } from '../store/transportStore';

export function watchModel(account: string, receive: (status: NlpDependencyStatus) => void, failed: (error: unknown) => void) {
  const session = bridgeTransportStore.getState().session;
  return websocketService.watchModel(sample => {
    if (session !== bridgeTransportStore.getState().session || account !== sample.creator_account_id) return;
    const value = modelStatus.safeParse(sample.value);
    if (sample.status === 'current' && value.success) receive(value.data);
    else failed(new NlpDependenciesHttpError(sample.status === 'denied' ? 403 : 503));
  });
}
