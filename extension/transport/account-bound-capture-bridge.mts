import {
  type CaptureDelivery,
  type CaptureObservation,
  type RecordObservation,
  CAPTURE_DELIVERY_TYPE,
  isCaptureDelivery,
} from '../capture/envelopes.mts';
import {
  type CaptureConsent,
  assertCaptureContext,
  captureSenderKey,
  isCaptureContextError,
} from '../runtime/capture-context.mts';

import { isRecord, oneOf } from '../contracts/values.mts';
import type { OperationLease, OperationScope } from '../runtime/operation-scope.mts';
import type { AgentRuntime } from './agent-runtime-core.mts';
import type { ProvisioningIdentityBridge } from './provisioning-identity.mts';
import type { CaptureDiagnostics } from './read-only-capture-ingestion.mts';
import type { DeliveryCaptureIngestionService } from './read-only-delivery-capture-ingestion.mts';

function observationWithoutPageEpoch(observation: RecordObservation) {
  const { event_type, observed_at, source_path, creator_platform_user_id, context_chat_id, record } = observation;
  return { event_type, observed_at, source_path, creator_platform_user_id, context_chat_id, record };
}

interface CaptureBridgeOptions {
  ingestion: Pick<DeliveryCaptureIngestionService, 'ingest' | 'rejectBridgeMessage'>;
  runtime: Pick<AgentRuntime, 'configuration' | 'transport' | 'wake'>;
  provisioningIdentityBridge: Pick<ProvisioningIdentityBridge, 'withCaptureContext'>;
  allowsCapture: () => boolean;
  currentConsent?: () => CaptureConsent | null | undefined;
  ensureReady?: () => Promise<unknown>;
  diagnostics: Pick<CaptureDiagnostics, 'record'>;
  operationScope?: Pick<OperationScope, 'run'> | null;
  chromeApi?: typeof chrome;
}

export function createAccountBoundCaptureMessageBridge({
  ingestion,
  runtime,
  provisioningIdentityBridge,
  allowsCapture,
  currentConsent = () => null,
  ensureReady = () => Promise.resolve(),
  diagnostics,
  operationScope = null,
  chromeApi = globalThis.chrome,
}: CaptureBridgeOptions) {
  if (
    typeof ingestion?.ingest !== 'function'
    || typeof ingestion?.rejectBridgeMessage !== 'function'
  ) throw new Error('Capture ingestion service is required');
  if (typeof runtime?.wake !== 'function') throw new Error('Agent runtime is required');
  if (typeof provisioningIdentityBridge?.withCaptureContext !== 'function') {
    throw new Error('Provisioning identity bridge is required');
  }
  if (typeof allowsCapture !== 'function') throw new Error('Capture authorization is required');
  if (typeof diagnostics?.record !== 'function') throw new Error('Capture diagnostics are required');
  if (operationScope !== null && typeof operationScope?.run !== 'function') {
    throw new Error('Capture operation scope is invalid');
  }
  if (!chromeApi?.runtime?.onMessage?.addListener) {
    throw new Error('chrome.runtime.onMessage is unavailable');
  }

  let registered = false;

  const rejectContext = (error: unknown, eventType: CaptureObservation['event_type']) => {
    const code = isCaptureContextError(error)
      ? error.code
      : isRecord(error) && oneOf(error.code, ['scope_closed', 'capture_transition', 'capture_reconcile', 'capture_disabled'])
        ? 'capture_disabled'
        : 'enqueue_failed';
    diagnostics.record(code, eventType);
    return {
      ok: false,
      code,
      retryable: code === 'enqueue_failed',
    };
  };

  const ingestAuthorized = (
    delivery: CaptureDelivery, observation: RecordObservation, sender: chrome.runtime.MessageSender,
    transport: AgentRuntime['transport'], lease: OperationLease | null,
  ) => (
    provisioningIdentityBridge.withCaptureContext(sender, async (context, assertDocumentCurrent = () => {}) => {
      const assertAuthorized = () => {
        lease?.assertCurrent();
        assertDocumentCurrent();
        if (!allowsCapture()) throw Object.assign(new Error('capture_disabled'), { code: 'capture_disabled' });
        assertCaptureContext({
          sender, extensionId: chromeApi.runtime.id, context,
          consent: currentConsent(), delivery,
          configuration: runtime.configuration?.activeDocument,
          boundCreatorAccountId: transport?.creatorAccountId,
          observation,
        });
        if (runtime.transport && runtime.transport !== transport) {
          throw Object.assign(new Error('account_mismatch'), { code: 'account_mismatch' });
        }
      };
      assertAuthorized();
      const result = await ingestion.ingest(observationWithoutPageEpoch(observation), {
        delivery, transport, guard: { signal: lease?.signal ?? null, assertCurrent: assertAuthorized },
      });
      return result;
    })
  );

  const performCapture = async (delivery: CaptureDelivery, sender: chrome.runtime.MessageSender, lease: OperationLease | null = null) => {
    const observation = delivery.observation;
    if (observation.event_type === 'hook.diagnostic') {
      return ingestion.ingest(observation, { delivery });
    }
    if (!allowsCapture()) {
      diagnostics.record('capture_disabled', observation.event_type);
      return { ok: false, code: 'capture_disabled', retryable: false };
    }
    lease?.assertCurrent();
    // Once the account runtime is initialized, local encrypted acceptance must
    // not depend on Brain reachability. DeliveryAcceptance persists first and
    // flushes best-effort; a fresh wake is only required when no local runtime
    // (and therefore no unsealed account storage) exists yet.
    const transport = runtime.transport ?? await runtime.wake();
    lease?.assertCurrent();
    const bound = 'creatorAccountId' in transport ? transport : null;
    return ingestAuthorized(delivery, observation, sender, bound, lease);
  };

  const listener = (message: unknown, sender: chrome.runtime.MessageSender, sendResponse: (response: unknown) => void) => {
    if (!isRecord(message) || !oneOf(message.type, [CAPTURE_DELIVERY_TYPE, 'ofca.capture.context.query'])) return false;
    try {
      captureSenderKey(sender, chromeApi.runtime.id);
    } catch {
      return false;
    }
    if (message.type === 'ofca.capture.context.query') {
      void ensureReady().then(() => sendResponse({
        ok: true, consent_epoch: currentConsent()?.consent_epoch ?? null,
      }), () => sendResponse({ ok: false }));
      return true;
    }
    if (!isCaptureDelivery(message)) {
      sendResponse(ingestion.rejectBridgeMessage());
      return false;
    }

    void (async () => {
      const observation = message.observation;
      try {
        await ensureReady();
        return operationScope === null
          ? await performCapture(message, sender)
          : await operationScope.run((lease) => performCapture(message, sender, lease));
      } catch (error) {
        return rejectContext(error, observation.event_type);
      }
    })().then(
      (response) => sendResponse(response),
      () => sendResponse({ ok: false, code: 'enqueue_failed', retryable: true }),
    );
    return true;
  };

  return Object.freeze({
    register() {
      if (registered) return;
      chromeApi.runtime.onMessage.addListener(listener);
      registered = true;
    },
    unregister() {
      if (!registered) return;
      chromeApi.runtime.onMessage.removeListener?.(listener);
      registered = false;
    },
    listener,
  });
}
