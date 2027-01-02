import {
  CAPTURE_DELIVERY_TYPE,
  CAPTURE_DELIVERY_VERSION,
  CAPTURE_MESSAGE_TYPE,
  CAPTURE_CONTROLLER_VERSION,
  PAGE_CONTROL_MESSAGE_TYPE,
  PAGE_CONTROL_VERSION,
  PAGE_CONTROL_STATUS_TYPE,
  CAPTURE_STATE_QUERY_TYPE,
  PREVIEW_MESSAGE_TYPE,
  type CaptureDelivery,
  type CaptureEnvelope,
  type PageStatus,
  isPageStatus,
  isCaptureEnvelope,
  isPreviewEnvelope,
  isProvisioningIdentityEnvelope,
} from './capture/envelopes.mts';
import { reportBrowserFocus } from './runtime/browser-focus.mts';
import { installContentReports } from './capture/content-reports.mts';
import { isRecord, oneOf } from './contracts/values.mts';
import { CaptureDeliveryQueue } from './capture/delivery-queue.mts';

type CaptureBridgeGlobals = {
  __OFCA_CAPTURE_BRIDGE_CONTROLLER__?: { version: string | number; resume(): Promise<void>; stop(): void };
  __OFCA_CAPTURE_BRIDGE_ACTIVE__?: boolean;
};

function errorCode(error: unknown) {
  return isRecord(error) && typeof error.code === 'string' ? error.code : undefined;
}

function failed(response: unknown) {
  return !isRecord(response) || response.ok !== true;
}

(function installCaptureBridge() {
  const bridge: typeof globalThis & CaptureBridgeGlobals = globalThis;
  const previous = bridge.__OFCA_CAPTURE_BRIDGE_CONTROLLER__;
  if (previous?.version === CAPTURE_CONTROLLER_VERSION) {
    void previous.resume();
    return;
  }
  previous?.stop?.();
  if (bridge.__OFCA_CAPTURE_BRIDGE_ACTIVE__) return;
  bridge.__OFCA_CAPTURE_BRIDGE_ACTIVE__ = true;

  const reports = installContentReports();
  const pageOrigin = window.location.origin;
  const page: (Document & { prerendering?: boolean }) | undefined = window.document;
  let active = true;
  let forwarding = false;
  let stateGeneration = 0;
  const statusWaiters = new Set<(status: PageStatus | null) => void>();
  let droppedEnvelopeCount = 0;
  let deliveryFailureCount = 0;

  function reportBridgeDrop(reason: string) {
    droppedEnvelopeCount += 1;
    console.warn('[Conversation Analytics] page observation rejected', {
      reason,
      count: droppedEnvelopeCount,
    });
  }

  function reportDeliveryFailure(reason = 'runtime_delivery_failed') {
    deliveryFailureCount += 1;
    console.warn('[Conversation Analytics] local observation delivery failed', {
      reason,
      count: deliveryFailureCount,
    });
  }

  function sendRuntimeMessage(message: unknown, signal: AbortSignal | null = null) {
    return new Promise<unknown>((resolve, reject) => {
      signal?.throwIfAborted();
      let settled = false;
      const timeout = setTimeout(() => {
        if (settled) return;
        settled = true;
        signal?.removeEventListener('abort', abort);
        reject(Object.assign(new Error('runtime_delivery_timeout'), {
          code: 'runtime_delivery_timeout',
        }));
      }, 5_000);
      const abort = () => {
        if (settled) return;
        settled = true;
        clearTimeout(timeout);
        reject(signal?.reason instanceof Error ? signal.reason : new DOMException('Aborted', 'AbortError'));
      };
      signal?.addEventListener('abort', abort, { once: true });
      try {
        chrome.runtime.sendMessage(message, (response) => {
          if (settled) return;
          settled = true;
          clearTimeout(timeout);
          signal?.removeEventListener('abort', abort);
          if (chrome.runtime.lastError) {
            reject(new Error(chrome.runtime.lastError.message));
            return;
          }
          resolve(response);
        });
      } catch (error) {
        if (settled) return;
        settled = true;
        clearTimeout(timeout);
        signal?.removeEventListener('abort', abort);
        reject(error instanceof Error ? error : new Error('runtime_delivery_failed'));
      }
    });
  }

  let consentEpoch: string | null = null;
  const createQueue = () => new CaptureDeliveryQueue({
    send: sendRuntimeMessage,
    onDrop: reason => reports.reportDrop(reason),
  });
  let deliveryQueue = createQueue();

  function enqueueCaptureDelivery(delivery: CaptureDelivery) {
    try {
      void deliveryQueue.enqueue(delivery).catch((error: unknown) => {
        reportDeliveryFailure(errorCode(error) ?? 'runtime_delivery_failed');
      });
    } catch (error) {
      reportDeliveryFailure(errorCode(error) ?? 'delivery_queue_full');
    }
  }

  function makeCaptureDelivery(envelope: CaptureEnvelope, epoch: string): CaptureDelivery {
    return {
      type: CAPTURE_DELIVERY_TYPE,
      version: CAPTURE_DELIVERY_VERSION,
      delivery_id: crypto.randomUUID(),
      created_at_ms: Date.now(),
      consent_epoch: epoch,
      observation: envelope.observation,
    };
  }

  function pageControl(action: string) {
    if (!chrome.runtime?.id) return;
    window.postMessage({ type: PAGE_CONTROL_MESSAGE_TYPE, version: PAGE_CONTROL_VERSION, action }, pageOrigin);
  }

  function pause() {
    forwarding = false;
    consentEpoch = null;
    stateGeneration += 1;
    deliveryQueue.close('capture_paused');
    pageControl('pause');
  }

  async function resume(fromStatus = false) {
    // A preloaded page gets no reply. It asks when the browser shows it.
    if (!active || page?.prerendering) return;
    const generation = ++stateGeneration;
    try {
      const response = await sendRuntimeMessage({ type: CAPTURE_STATE_QUERY_TYPE });
      if (!active || generation !== stateGeneration) return;
      if (!isRecord(response) || response.ok !== true || !oneOf(response.mode, ['full', 'preview'])
        || typeof response.consent_epoch !== 'string') { pause(); return; }
      if (consentEpoch !== response.consent_epoch || !forwarding) {
        pause();
        deliveryQueue = createQueue();
      }
      consentEpoch = response.consent_epoch;
      forwarding = true;
      pageControl('resume');
      pageControl('refresh_identity');
    } catch {
      if (active && generation === stateGeneration) {
        if (fromStatus) detach();
        else pause();
        reportDeliveryFailure('capture_context_unavailable');
      }
    }
  }

  function forwardRuntimeMessage(message: unknown, isDeliveryFailure = failed) {
    void sendRuntimeMessage(message).then(
      (response) => {
        if (isDeliveryFailure(response)) reportDeliveryFailure();
      },
      () => reportDeliveryFailure(),
    );
  }

  const shown = () => { void resume(); };

  function pageMessageListener(event: MessageEvent<unknown>) {
    if (event.source !== window || event.origin !== pageOrigin) return;
    // An update can leave this listener alive after its runtime has gone away.
    if (!chrome.runtime?.id) { stop(); return; }
    const envelope = event.data;
    if (!isRecord(envelope)) return;
    if (envelope?.type === PAGE_CONTROL_STATUS_TYPE && envelope.version === PAGE_CONTROL_VERSION) {
      if (!isPageStatus(envelope.status)) return;
      reports.observePageStatus(envelope.status);
      if (active && forwarding && envelope.status.active === true && envelope.status.forwarding === false) {
        // A late hook needs confirmation from the current worker. Cached
        // consent can outlive the isolated world's connection to that worker.
        void resume(true);
      }
      for (const resolve of [...statusWaiters]) resolve(envelope.status);
      if (active && envelope.status) forwardRuntimeMessage({ type: 'ofca.observer.state',
        status: { ...envelope.status, active: active && envelope.status.active, forwarding: forwarding && envelope.status.forwarding } }, () => false);
      return;
    }
    if (!active || !forwarding) return;
    if (envelope?.type === CAPTURE_MESSAGE_TYPE) {
      if (!isCaptureEnvelope(envelope)) {
        reportBridgeDrop('invalid_capture_envelope');
        return;
      }
      if (consentEpoch === null) return;
      enqueueCaptureDelivery(makeCaptureDelivery(envelope, consentEpoch));
      return;
    }
    if (envelope?.type === PREVIEW_MESSAGE_TYPE) {
      if (!isPreviewEnvelope(envelope)) {
        reportBridgeDrop('invalid_preview_envelope');
        return;
      }
      forwardRuntimeMessage({ type: 'ofca.preview.delivery', consent_epoch: consentEpoch, envelope });
      return;
    }
    if (!isProvisioningIdentityEnvelope(envelope)) {
      if (envelope?.type === 'ofca.provisioning.identity.update') {
        reportBridgeDrop('invalid_identity_envelope');
      }
      return;
    }
    forwardRuntimeMessage(envelope);
  }

  function stop() {
    if (!active) return;
    pause();
    pageControl('stop');
    detach();
  }

  function detach() {
    active = false;
    forwarding = false;
    deliveryQueue.close('capture_stopped');
    window.removeEventListener('message', pageMessageListener);
    window.removeEventListener('pagehide', stop);
    window.removeEventListener('focus', reportBrowserFocus);
    window.removeEventListener('visibilitychange', reportBrowserFocus);
    page?.removeEventListener('prerenderingchange', shown);
    delete bridge.__OFCA_CAPTURE_BRIDGE_CONTROLLER__;
    delete bridge.__OFCA_CAPTURE_BRIDGE_ACTIVE__;
    try { chrome.runtime?.onMessage.removeListener?.(runtimeMessageListener); } catch { /* Runtime retired. */ }
  }

  const runtimeMessageListener = (message: unknown, _sender: chrome.runtime.MessageSender, sendResponse: (response: unknown) => void) => {
    if (!isRecord(message) || message.type !== PAGE_CONTROL_MESSAGE_TYPE) return false;
    if (message.action === 'status' && message.version === PAGE_CONTROL_VERSION) {
      const finish = (status: PageStatus | null) => {
        clearTimeout(timer);
        statusWaiters.delete(finish);
        sendResponse?.(status ? { ...status, active: active && status.active,
          forwarding: forwarding && status.forwarding } : null);
      };
      statusWaiters.add(finish);
      const timer = setTimeout(() => finish(null), 1_000);
      pageControl('status');
      return true;
    }
    if (oneOf(message.action, ['pause', 'resume']) && message.version === PAGE_CONTROL_VERSION) {
      if (active) {
        if (message.action === 'pause') pause();
        else {
          void resume().then(() => sendResponse?.({ ok: forwarding }));
          return true;
        }
      }
      sendResponse?.({ ok: active });
      return false;
    }
    if (message.action === 'reset_identity' && message.version === PAGE_CONTROL_VERSION && active) {
      pause();
      pageControl('reset_identity');
      sendResponse?.({ ok: true });
      return false;
    }
    if (message.action === 'withdraw_identity' && message.version === PAGE_CONTROL_VERSION && active) {
      pageControl('withdraw_identity');
      sendResponse?.({ ok: true });
      return false;
    }
    if (message.action === 'refresh_identity' && message.version === PAGE_CONTROL_VERSION && active) {
      pageControl('refresh_identity');
      sendResponse?.({ ok: true });
      return false;
    }
    if (message.action !== 'stop' || message.version !== PAGE_CONTROL_VERSION) return false;
    stop();
    sendResponse?.({ ok: true });
    return false;
  };
  chrome.runtime.onMessage.addListener(runtimeMessageListener);
  bridge.__OFCA_CAPTURE_BRIDGE_CONTROLLER__ = Object.freeze({ version: CAPTURE_CONTROLLER_VERSION, resume, stop });
  window.addEventListener('message', pageMessageListener);
  window.addEventListener('pagehide', stop);
  window.addEventListener('focus', reportBrowserFocus);
  window.addEventListener('visibilitychange', reportBrowserFocus);
  page?.addEventListener('prerenderingchange', shown);
  void resume();
})();
