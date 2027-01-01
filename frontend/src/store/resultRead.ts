import { bridgeTransportStore, isAway } from './transportStore';
import { AnalyticsClientError } from '../analytics';
import { FindingsClientError } from '../analytics/findingsClient';
import { MessageApiError } from '../services/messageApi';
import { QuestionApiError } from '../services/questionApi';
import { analyticsDeadline, answerTo, type ReadSignal, type Store } from '../services/startupReadiness';
import { CONNECTION_GRACE_MS } from '../utils/connectionGrace';
import { recoveryOfStatus, type ReadFailure, type Recovery } from '../utils/failure';

/** What follows a failed read. */
export function recoveryOf(error: unknown): Recovery {
  if (error instanceof QuestionApiError && error.state === 'stale') return 'none';
  if (error instanceof FindingsClientError) return error.recovery;
  return error instanceof AnalyticsClientError || error instanceof QuestionApiError || error instanceof MessageApiError
    ? recoveryOfStatus(error.status) : 'repeats';
}

// The deadline belongs to one attempt. The quiet interval starts with the first and spans the others. A lost connection ends the attempt.
// The next one starts after a pause, or at once when the connection or the window is back.
export class ResultRead {
  private notice?: ReturnType<typeof setTimeout>;
  private started?: number;
  private delay = 2000;
  private stopWaiting?: () => void;
  private failure?: ReadFailure;
  private shown = false;
  private signal?: AbortSignal;

  constructor(private readonly store: Store,
    private readonly transport: { getState(): Parameters<typeof isAway>[0]; subscribe(listener: () => void): () => void } = bridgeTransportStore) {}

  get retrying() { return this.failure?.recovery === 'repeats'; }

  reset() {
    this.stopWaiting?.();
    this.stopWaiting = undefined;
    this.startOver();
    this.shown = false;
    this.failure = undefined;
  }

  private startOver() {
    clearTimeout(this.notice);
    this.started = this.notice = undefined;
    this.delay = 2000;
  }

  async run<T>(controller: AbortController, load: (signal: ReadSignal) => Promise<T>) {
    this.signal = controller.signal;
    const checkConnection = () => { if (isAway(this.transport.getState())) controller.abort(new TypeError('No connection')); };
    checkConnection();
    controller.signal.throwIfAborted();
    this.stopWaiting?.();
    this.started ??= performance.now();
    const { signal } = controller;
    const cancel = analyticsDeadline(() => controller.abort(new DOMException('Timed out', 'TimeoutError')), this.store);
    const stopped = Promise.withResolvers<never>();
    const abort = () => stopped.reject(signal.reason);
    signal.addEventListener('abort', abort);
    const unsubscribe = this.transport.subscribe(checkConnection);
    try {
      return await Promise.race([load(signal as ReadSignal), stopped.promise]);
    } finally {
      cancel();
      unsubscribe();
      signal.removeEventListener('abort', abort);
    }
  }

  /** Repeats a read that can still succeed. `show` tells the page about the failure: at once when nothing follows,
   * else once the quiet interval is over and again for every later failure. */
  failed(error: unknown, repeat: () => void, show?: (failure: ReadFailure) => void) {
    const { signal } = this;
    const recovery = recoveryOf(error);
    const status = error instanceof QuestionApiError || error instanceof MessageApiError || error instanceof AnalyticsClientError
      ? error.status : null;
    const answer = (signal && answerTo(signal)) ?? (status ? String(status) : null);
    const failure = { recovery, since: this.failure?.since ?? Date.now(), next: null,
      answer: answer !== '200' ? answer : signal?.aborted ? null : 'unreadable' };
    if (recovery !== 'repeats') {
      this.reset();
      this.failure = failure;
      show?.(failure);
      return false;
    }
    this.stopWaiting?.();
    let away = isAway(this.transport.getState());
    if (away) this.startOver();
    const told = { ...failure, next: away ? null : Date.now() + this.delay };
    this.failure = told;
    // A repeat can start while its store isn't ready. The read then waits for it, without its deadline.
    const again = () => {
      if (away) return;
      this.stopWaiting?.();
      // A returning window or connection can bring the next attempt forward.
      if (this.shown && (!told.next || told.next > Date.now())) show?.({ ...told, next: Date.now() });
      repeat();
    };
    const timer = away ? undefined : setTimeout(again, this.delay);
    const connection = this.transport.subscribe(() => {
      if (isAway(this.transport.getState())) away = true;
      else if (away) { away = false; this.startOver(); again(); }
    });
    const seen = () => { if (!away && !document.hidden) again(); };
    document.addEventListener('visibilitychange', seen);
    this.stopWaiting = () => {
      this.stopWaiting = undefined;
      clearTimeout(timer);
      connection();
      document.removeEventListener('visibilitychange', seen);
    };
    if (!away) this.delay = Math.min(30000, 2 * this.delay);
    if (show) {
      // The last failure decides what the page says.
      clearTimeout(this.notice);
      const tell = () => { this.shown = true; show(told); };
      const remaining = CONNECTION_GRACE_MS - (performance.now() - (this.started ??= performance.now()));
      if (this.shown || !away && remaining <= 0) tell();
      else if (!away) this.notice = setTimeout(tell, remaining);
    }
    return true;
  }
}
