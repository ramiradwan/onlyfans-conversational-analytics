import { CAPTURE_LIMITS } from '../capture/limits.mjs';
import type { DeliveryEnvelope, DeliveryInput, DeliveryResult, TransactionGuard } from './ingestion-types.mts';

export const DELIVERY_RECEIPT_SCHEMA = 'ofca-delivery-receipt/v1';
export const DELIVERY_RECEIPT_RETENTION_MS = 10 * 60_000;

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null;
}

function stable(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(stable);
  if (isObject(value)) {
    return Object.fromEntries(Object.keys(value).sort().map((key) => [key, stable(value[key])]));
  }
  return value;
}

export function assertDeliveryFresh(delivery: DeliveryEnvelope, now = Date.now()) {
  if (!Number.isSafeInteger(delivery?.created_at_ms)
    || delivery.created_at_ms > now
    || now - delivery.created_at_ms >= CAPTURE_LIMITS.retryWindowMs) {
    throw Object.assign(new Error('delivery_expired'), { code: 'delivery_expired', retryable: false });
  }
}

interface AcceptancePorts {
  transport: { flushOutbox(): unknown };
  outbox: { enqueueDelivery(input: DeliveryInput, guard: TransactionGuard): Promise<DeliveryResult> };
  now?: () => number;
  cryptoApi?: Crypto;
}

export type DeliveryTransport = AcceptancePorts['transport'] & { outbox: AcceptancePorts['outbox'] | null };
type AcceptanceInput = Pick<DeliveryInput, 'delivery' | 'change' | 'parentChange'> & { guard?: TransactionGuard };

export class DeliveryAcceptance {
  readonly transport: AcceptancePorts['transport'];
  readonly outbox: AcceptancePorts['outbox'];
  readonly now: () => number;
  readonly cryptoApi: Crypto;

  constructor({ transport, outbox, now = Date.now, cryptoApi = globalThis.crypto }: AcceptancePorts) {
    if (typeof transport?.flushOutbox !== 'function') throw new Error('Capture transport is required');
    if (typeof outbox?.enqueueDelivery !== 'function') throw new Error('Transactional delivery outbox is required');
    this.transport = transport;
    this.outbox = outbox;
    this.now = now;
    this.cryptoApi = cryptoApi;
  }

  async accept({ delivery, change, parentChange = null, guard = {} }: AcceptanceInput) {
    guard.signal?.throwIfAborted();
    guard.assertCurrent?.();
    assertDeliveryFresh(delivery, this.now());
    const bytes = new TextEncoder().encode(JSON.stringify(stable({ delivery, change, parentChange })));
    const hash = await this.cryptoApi.subtle.digest('SHA-256', bytes);
    const payloadDigest = [...new Uint8Array(hash)].map((byte) => byte.toString(16).padStart(2, '0')).join('');
    const result = await this.outbox.enqueueDelivery({
      delivery, change, parentChange, payloadDigest, now: this.now,
    }, guard);
    // Local acceptance is committed; companion availability cannot change the ACK.
    void Promise.resolve().then(() => this.transport.flushOutbox()).catch(() => undefined);
    return result;
  }
}
