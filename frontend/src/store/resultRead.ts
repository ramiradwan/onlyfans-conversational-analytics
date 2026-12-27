import { ZodError } from 'zod';

import { bridgeTransportStore, isAway, type BridgeTransportStore } from './transportStore';
import { AnalyticsClientError, AnalyticsContractError } from '../analytics';
import { FindingsClientError } from '../analytics/findingsClient';
import { FindingsContractError } from '../analytics/findingsContract';
import { LiteralsContractError } from '../analytics/literalsContract';
import { analyticsDeadline, readiness, type Store } from '../services/startupReadiness';

function canRepeat(error: unknown) {
  if (error instanceof AnalyticsClientError) return !error.status || error.status >= 500;
  if (error instanceof FindingsClientError) return error.retryable;
  return !(error instanceof AnalyticsContractError || error instanceof FindingsContractError ||
    error instanceof LiteralsContractError || error instanceof ZodError || error instanceof SyntaxError ||
    error instanceof DOMException && error.name === 'AbortError');
}

// The deadline belongs to one attempt. The quiet interval spans all its retries. A lost connection ends the attempt,
// and the next one starts when it is back.
export class ResultRead {
  private timer?: ReturnType<typeof setTimeout>;
  private notice?: ReturnType<typeof setTimeout>;
  private started?: number;
  private delay = 2000;
  private stopWaiting?: () => void;

  constructor(private readonly store: Store = 'analytics',
    private readonly transport: Pick<BridgeTransportStore, 'getState' | 'subscribe'> = bridgeTransportStore) {}

  get retrying() { return this.timer !== undefined || this.stopWaiting !== undefined; }

  reset() {
    this.stopWaiting?.();
    this.stopWaiting = undefined;
    clearTimeout(this.timer);
    clearTimeout(this.notice);
    this.started = this.notice = this.timer = undefined;
    this.delay = 2000;
  }

  async run<T>(controller: AbortController, load: () => Promise<T>) {
    const checkConnection = () => { if (isAway(this.transport.getState())) controller.abort(new TypeError('No connection')); };
    checkConnection();
    controller.signal.throwIfAborted();
    clearTimeout(this.timer);
    this.started ??= Date.now();
    const { signal } = controller;
    const cancel = analyticsDeadline(() => controller.abort(new DOMException('Timed out', 'TimeoutError')), this.store);
    const stopped = Promise.withResolvers<never>();
    const abort = () => stopped.reject(signal.reason);
    signal.addEventListener('abort', abort);
    const unsubscribe = this.transport.subscribe(checkConnection);
    try {
      return await Promise.race([load(), stopped.promise]);
    } finally {
      cancel();
      unsubscribe();
      signal.removeEventListener('abort', abort);
    }
  }

  failed(error: unknown, repeat: () => void, show?: () => void) {
    if (!canRepeat(error)) { this.reset(); return false; }
    const next = () => { if (!readiness() || readiness()?.[this.store] === 'ready') repeat(); };
    if (isAway(this.transport.getState())) {
      this.reset();
      this.stopWaiting = this.transport.subscribe(() => {
        if (isAway(this.transport.getState())) return;
        this.reset();
        next();
      });
      return true;
    }
    clearTimeout(this.timer);
    this.timer = setTimeout(next, this.delay);
    this.delay = Math.min(30000, 2 * this.delay);
    if (show && !this.notice) {
      const remaining = 12000 - (Date.now() - (this.started ?? Date.now()));
      if (remaining > 0) this.notice = setTimeout(show, remaining);
      else show();
    }
    return true;
  }
}
