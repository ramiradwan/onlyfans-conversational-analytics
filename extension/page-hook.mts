import { attachBrowser } from './capture/browser-attachment.mts';
import {
  CAPTURE_CONTROLLER_VERSION,
  PAGE_CONTROL_MESSAGE_TYPE,
  PAGE_CONTROL_VERSION,
  PAGE_CONTROL_STATUS_TYPE,
  type CaptureMode,
  type PageStatus,
} from './capture/envelopes.mts';
import { createPageIdentity } from './capture/page-identity.mts';
import { isRecord, oneOf } from './contracts/values.mts';

declare global {
  var __OFCA_CAPTURE_MODE__: CaptureMode | undefined;
}

interface PageController {
  version: string | number;
  readonly mode: CaptureMode;
  configure(mode: CaptureMode): void;
  stop(): void;
}

const modes = ['identity', 'preview', 'full'] as const;

(function installObservationHook() {
  const page: typeof globalThis & { __OFCA_PAGE_HOOK_CONTROLLER__?: PageController } = globalThis;
  const mode = page.__OFCA_CAPTURE_MODE__;
  if (!oneOf(mode, modes)) return;
  // A compatible observer owns the document for its whole lifetime. Changing
  // consent fences in-flight responses without detaching existing sockets.
  const previous = page.__OFCA_PAGE_HOOK_CONTROLLER__;
  if (previous?.version === CAPTURE_CONTROLLER_VERSION) {
    previous.configure(mode);
    return;
  }
  previous?.stop?.();

  const targetOrigin = window.location.origin;
  const identity = createPageIdentity(mode, message => {
    try {
      window.postMessage(message, targetOrigin);
    } catch {
      // A non-cloneable value is dropped without logging its contents.
    }
  });
  const browser = attachBrowser(identity, targetOrigin, postStatus);

  function stop() {
    if (!identity.active) return;
    identity.stop();
    browser.detach();
    window.removeEventListener('message', controlListener);
    Reflect.deleteProperty(page, '__OFCA_CAPTURE_MODE__');
    delete page.__OFCA_PAGE_HOOK_CONTROLLER__;
  }

  function postStatus() {
    const { mode, active, forwarding } = identity;
    const status: PageStatus = { mode, active, forwarding, ws2_socket_open: browser.socketOpen() };
    window.postMessage({ type: PAGE_CONTROL_STATUS_TYPE, version: PAGE_CONTROL_VERSION, status }, targetOrigin);
  }

  function controlListener(event: MessageEvent<unknown>) {
    if (event.source !== window || event.origin !== targetOrigin) return;
    const message = event.data;
    if (!isRecord(message) || Object.keys(message).length !== 3
      || message.type !== PAGE_CONTROL_MESSAGE_TYPE || message.version !== PAGE_CONTROL_VERSION) return;
    switch (message.action) {
      case 'reset_identity': identity.reset(); break;
      case 'withdraw_identity': identity.withdrawIdentity(); break;
      case 'stop': stop(); break;
      case 'status': postStatus(); break;
      case 'pause': identity.pause(); break;
      case 'resume': identity.resume(); break;
      case 'refresh_identity': identity.refreshIdentity(); break;
    }
  }

  window.addEventListener('message', controlListener);
  function configure(nextMode: CaptureMode) {
    if (!identity.active || !oneOf(nextMode, modes)) return;
    identity.configure(nextMode);
    postStatus();
  }
  page.__OFCA_PAGE_HOOK_CONTROLLER__ = Object.freeze({
    version: CAPTURE_CONTROLLER_VERSION, get mode() { return identity.mode; }, configure, stop,
  });
  postStatus();
})();
