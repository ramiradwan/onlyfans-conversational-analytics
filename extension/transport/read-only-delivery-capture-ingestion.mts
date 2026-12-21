import {
  captureIsEnabled, failureCode, hasRetryDelay, mapPlatformObservation, placeholderChatForMessage,
  type CaptureDiagnostics, type CaptureRuntime,
} from './read-only-capture-ingestion.mts';
import { DeliveryAcceptance, type DeliveryTransport } from './delivery-acceptance-core.mts';
import type { DeliveryEnvelope, TransactionGuard } from './ingestion-types.mts';

type DeliveryOptions = {
  delivery?: DeliveryEnvelope;
  transport?: DeliveryTransport | null;
  guard?: TransactionGuard;
};

export class DeliveryCaptureIngestionService {
  readonly runtime: CaptureRuntime<DeliveryTransport>;
  readonly diagnostics: Pick<CaptureDiagnostics, 'record'>;
  readonly acceptances = new WeakMap<DeliveryTransport, DeliveryAcceptance>();

  constructor({ runtime, diagnostics }: {
    runtime: CaptureRuntime<DeliveryTransport>; diagnostics: Pick<CaptureDiagnostics, 'record'>;
  }) {
    this.runtime = runtime;
    this.diagnostics = diagnostics;
  }

  rejectBridgeMessage() {
    this.diagnostics.record('invalid_bridge_message');
    return { ok: false, code: 'invalid_bridge_message', retryable: false };
  }

  async ingest(observation: unknown, {
    delivery, transport: admittedTransport = null, guard = {},
  }: DeliveryOptions = {}) {
    const mapped = mapPlatformObservation(observation);
    if (!mapped.ok) {
      this.diagnostics.record(mapped.reason, mapped.eventType);
      return { ok: false, code: mapped.reason, retryable: false };
    }
    if (!delivery) return { ok: false, code: 'invalid_bridge_message', retryable: false };
    try {
      guard.signal?.throwIfAborted();
      guard.assertCurrent?.();
      const transport = admittedTransport ?? await this.runtime.wake();
      if (hasRetryDelay(transport)) {
        this.diagnostics.record('companion_recovery_backoff', mapped.eventType);
        return { ok: false, code: 'companion_recovery_backoff', retryable: true };
      }
      guard.assertCurrent?.();
      if (!captureIsEnabled(this.runtime.configuration?.activeDocument, mapped.resource, mapped.sourcePath)) {
        this.diagnostics.record('capture_disabled', mapped.eventType);
        return { ok: false, code: 'capture_disabled', retryable: false };
      }
      let acceptance = this.acceptances.get(transport);
      if (!acceptance) {
        if (!transport.outbox) throw new Error('Capture requires a durable outbox');
        acceptance = new DeliveryAcceptance({ transport, outbox: transport.outbox });
        this.acceptances.set(transport, acceptance);
      }
      const parentChange = mapped.change.type === 'message.upsert' ? placeholderChatForMessage(mapped.change) : null;
      const commitGuard = { ...guard, assertCurrent: () => {
        guard.assertCurrent?.();
        if (!captureIsEnabled(this.runtime.configuration?.activeDocument, mapped.resource, mapped.sourcePath)) {
          throw Object.assign(new Error('capture_disabled'), { code: 'capture_disabled', retryable: false });
        }
      } };
      const result = await acceptance.accept({ delivery, change: mapped.change, parentChange, guard: commitGuard });
      return { ...result, event_type: mapped.eventType };
    } catch (error) {
      const permanent = ['delivery_id_conflict', 'delivery_expired', 'capture_disabled',
        'stale_capture_context', 'account_mismatch', 'identity_required'];
      const reason = failureCode(error);
      const code = reason === 'companion_recovery_backoff' || permanent.includes(reason) ? reason : 'enqueue_failed';
      this.diagnostics.record(code, mapped.eventType);
      return { ok: false, code, retryable: code === 'enqueue_failed' || code === 'companion_recovery_backoff' };
    }
  }
}
