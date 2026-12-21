import type { CaptureDelivery } from './envelopes.mts';
import { isRecord } from '../contracts/values.mts';
import { CAPTURE_LIMITS, utf8Bytes } from './limits.mts';
export { CAPTURE_LIMITS, fitsUtf8, utf8Bytes } from './limits.mts';

export type DropReason = 'expired' | 'rejected';
type Receipt = Record<string, unknown> & { ok: true };
interface QueueOptions {
  send: (delivery: CaptureDelivery, signal: AbortSignal) => Promise<unknown>;
  now?: () => number;
  random?: () => number;
  maxEntries?: number;
  maxBytes?: number;
  attemptTimeoutMs?: number;
  onDrop?: (reason: DropReason) => void;
}

interface Entry {
  delivery: CaptureDelivery;
  bytes: number;
  resolve: (response: Receipt) => void;
  reject: (error: unknown) => void;
}

function isReceipt(value: unknown): value is Receipt {
  return isRecord(value) && value.ok === true;
}

function delay(ms: number, signal: AbortSignal) {
  return new Promise<void>((resolve, reject) => {
    signal.throwIfAborted();
    const cleanup = () => signal.removeEventListener('abort', abort);
    const timer = setTimeout(() => { cleanup(); resolve(); }, ms);
    const abort = () => { clearTimeout(timer); cleanup(); reject(signal.reason instanceof Error ? signal.reason : new DOMException('Aborted', 'AbortError')); };
    signal.addEventListener('abort', abort, { once: true });
  });
}

export class CaptureDeliveryQueue {
  readonly send: QueueOptions['send'];
  readonly now: () => number;
  readonly random: () => number;
  readonly maxEntries: number;
  readonly maxBytes: number;
  readonly attemptTimeoutMs: number;
  readonly onDrop: (reason: DropReason) => void;
  readonly entries: Entry[] = [];
  readonly controller = new AbortController();
  bytes = 0;
  processing: Promise<void> | null = null;

  constructor({ send, now = Date.now, random = Math.random,
    maxEntries = CAPTURE_LIMITS.queueEntries, maxBytes = CAPTURE_LIMITS.queueBytes,
    attemptTimeoutMs = 5_000,
    onDrop = () => {},
  }: QueueOptions) {
    if (typeof send !== 'function') throw new TypeError('Capture delivery sender is required');
    this.send = send;
    this.now = now;
    this.random = random;
    this.maxEntries = maxEntries;
    this.maxBytes = maxBytes;
    this.attemptTimeoutMs = attemptTimeoutMs;
    this.onDrop = onDrop;
  }

  enqueue(delivery: CaptureDelivery) {
    this.controller.signal.throwIfAborted();
    const bytes = utf8Bytes(JSON.stringify(delivery));
    if (bytes > CAPTURE_LIMITS.envelopeBytes) {
      this.onDrop('rejected');
      throw Object.assign(new Error('capture_delivery_too_large'), { code: 'capture_delivery_too_large' });
    }
    if (this.entries.length >= this.maxEntries || this.bytes + bytes > this.maxBytes) {
      this.onDrop('rejected');
      throw Object.assign(new Error('delivery_queue_full'), { code: 'delivery_queue_full' });
    }
    const result = new Promise<Receipt>((resolve, reject) => {
      this.entries.push({ delivery: structuredClone(delivery), bytes, resolve, reject });
    });
    this.bytes += bytes;
    this.#start();
    return result;
  }

  #start() {
    if (this.processing !== null || this.controller.signal.aborted) return;
    this.processing = this.#drain().finally(() => {
      this.processing = null;
      if (this.entries.length > 0) this.#start();
    });
  }

  async #drain() {
    while (this.entries.length > 0 && !this.controller.signal.aborted) {
      const item = this.entries[0];
      if (!item) break;
      try { item.resolve(await this.#deliver(item.delivery, this.controller.signal)); }
      catch (error) {
        if (!this.controller.signal.aborted) this.onDrop(isRecord(error) && error.code === 'delivery_expired' ? 'expired' : 'rejected');
        item.reject(error);
      }
      finally {
        if (this.entries[0] === item) {
          this.entries.shift();
          this.bytes -= item.bytes;
        }
      }
    }
  }

  #sendAttempt(delivery: CaptureDelivery, signal: AbortSignal, timeoutMs: number) {
    return new Promise<unknown>((resolve, reject) => {
      signal.throwIfAborted();
      const controller = new AbortController();
      let settled = false;
      const finish = (error: unknown, response?: unknown) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        signal.removeEventListener('abort', abort);
        if (error) {
          controller.abort(error);
          reject(error instanceof Error ? error : new Error('runtime_delivery_failed'));
        }
        else resolve(response);
      };
      const abort = () => finish(signal.reason);
      const timer = setTimeout(() => finish(Object.assign(new Error('runtime_delivery_timeout'), {
        code: 'runtime_delivery_timeout',
      })), timeoutMs);
      signal.addEventListener('abort', abort, { once: true });
      Promise.resolve().then(() => this.send(delivery, controller.signal)).then(
        (response) => finish(null, response), (error) => finish(error),
      );
    });
  }

  async #deliver(delivery: CaptureDelivery, signal: AbortSignal): Promise<Receipt> {
    let attempt = 0;
    while (this.now() - delivery.created_at_ms < CAPTURE_LIMITS.retryWindowMs) {
      signal.throwIfAborted();
      let response: unknown;
      try {
        response = await this.#sendAttempt(delivery, signal, Math.min(this.attemptTimeoutMs,
          CAPTURE_LIMITS.retryWindowMs - (this.now() - delivery.created_at_ms)));
      } catch { response = { ok: false, retryable: true }; }
      signal.throwIfAborted();
      if (isReceipt(response)) return response;
      if (isRecord(response) && response.retryable === false) {
        const code = typeof response.code === 'string' ? response.code : 'delivery_rejected';
        throw Object.assign(new Error(code), { code });
      }
      const remaining = CAPTURE_LIMITS.retryWindowMs - (this.now() - delivery.created_at_ms);
      if (remaining <= 0) break;
      const ceiling = Math.min(5_000, 250 * (2 ** attempt));
      attempt += 1;
      await delay(Math.min(remaining, Math.floor(this.random() * ceiling)), signal);
    }
    throw Object.assign(new Error('delivery_expired'), { code: 'delivery_expired' });
  }

  close(reason = 'capture_stopped') {
    if (!this.controller.signal.aborted) {
      this.controller.abort(Object.assign(new Error(reason), { code: reason }));
    }
    for (const item of this.entries) item.reject(this.controller.signal.reason);
    this.entries.length = 0;
    this.bytes = 0;
  }
}
