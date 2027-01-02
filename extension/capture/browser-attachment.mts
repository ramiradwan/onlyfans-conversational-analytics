import { parseBoundedJson, readBoundedJson } from './bounded-json.mts';
import { CAPTURE_LIMITS } from './limits.mts';
import type { PageIdentity } from './page-identity.mts';
import { createPageObservations, type RequestScope } from './page-observations.mts';
import { classifyPath, fetchMethod, scopedApiUrl, socketUrl } from './page-resources.mts';

type SocketListener = (event: MessageEvent<unknown>) => void;

// Preserve the receiver on each call and restore only our own wrapper.
function installMethod<T, K extends keyof T>(target: T, key: K, wrapper: T[K]) {
  const original = target[key];
  if (typeof original === 'function') target[key] = wrapper;
  return {
    original,
    restore() { if (target[key] === wrapper) target[key] = original; },
  };
}

export function attachBrowser(identity: PageIdentity, targetOrigin: string, postStatus: () => void) {
  const observations = createPageObservations(identity);
  const sockets = new Map<WebSocket, SocketListener>();
  const xhrRequests = new WeakMap<XMLHttpRequest, { url: URL | null; method: string | null }>();

  const originalWebSocket = window.WebSocket;
  let installedWebSocket: typeof WebSocket | null = null;
  if (typeof originalWebSocket === 'function') {
    installedWebSocket = new Proxy(originalWebSocket, {
      construct(target, args: ConstructorParameters<typeof WebSocket>, newTarget: typeof WebSocket) {
        const socket: WebSocket = Reflect.construct(target, args, newTarget);
        const url = socketUrl(args[0]);
        if (url) {
          const listener = observations.socketListener(url);
          socket.addEventListener('message', listener);
          socket.addEventListener('open', postStatus);
          socket.addEventListener('close', postStatus);
          sockets.set(socket, listener);
        }
        return socket;
      },
    });
    window.WebSocket = installedWebSocket;
  }

  async function observeFetchResponse(scope: RequestScope, response: Response) {
    try {
      if (response.ok === false) throw new Error('capture_http_error');
      if (scope.resource === 'messages' && response.url && response.url !== scope.url.href) return;
      const body = await readBoundedJson(response.clone(), CAPTURE_LIMITS.responseBytes, {
        canRead: () => observations.shouldRead(scope),
      });
      observations.response(scope, body, response.status, response.headers?.get?.('content-type'));
    } catch (error) {
      observations.failure(scope, response.status, error);
    }
  }

  async function observedFetch(this: Window, ...args: Parameters<typeof fetch>): Promise<Response> {
    const url = scopedApiUrl(args[0], targetOrigin);
    if (!url) return fetchHook.original.apply(this, args);
    const method = classifyPath(url.pathname) === 'messages' && identity.mode === 'full'
      ? fetchMethod(args[0], args[1]) : null;
    const scope = observations.begin(url, method);
    let response: Response;
    try {
      response = await fetchHook.original.apply(this, args);
    } catch (error) {
      identity.failIdentity(scope.identitySequence);
      throw error;
    }
    if (observations.shouldRead(scope, response.status)) void observeFetchResponse(scope, response);
    return response;
  }
  const fetchHook = installMethod(window, 'fetch', observedFetch);

  function observedOpen(this: XMLHttpRequest, method: string, rawUrl: string | URL, ...rest: unknown[]) {
    xhrRequests.set(this, { url: scopedApiUrl(rawUrl, targetOrigin),
      method: typeof method === 'string' ? method.toUpperCase() : null });
    Reflect.apply(openHook.original, this, [method, rawUrl, ...rest]);
  }
  function observedSend(this: XMLHttpRequest, ...args: Parameters<XMLHttpRequest['send']>): void {
    const request = xhrRequests.get(this);
    if (identity.active && request?.url) {
      const scope = observations.begin(request.url, request.method);
      this.addEventListener('loadend', () => {
        if (!observations.shouldRead(scope, this.status)) return;
        try {
          if (this.status < 200 || this.status >= 300) throw new Error('capture_http_error');
          if (scope.resource === 'messages' && this.responseURL && this.responseURL !== scope.url.href) return;
          const body = parseBoundedJson(this.responseType === 'json'
            ? JSON.stringify(this.response) : this.responseText, CAPTURE_LIMITS.responseBytes);
          observations.response(scope, body, this.status, this.getResponseHeader?.('content-type'));
        } catch (error) {
          observations.failure(scope, this.status, error);
        }
      }, { once: true });
    }
    return sendHook.original.apply(this, args);
  }
  const openHook = installMethod(XMLHttpRequest.prototype, 'open', observedOpen);
  const sendHook = installMethod(XMLHttpRequest.prototype, 'send', observedSend);

  const restored = (event: PageTransitionEvent) => { if (event.persisted) identity.awaitIdentity(); };
  const activated = () => { identity.awaitIdentity(true); };
  window.addEventListener('pageshow', restored);
  window.document?.addEventListener('prerenderingchange', activated);

  return {
    socketOpen() { return [...sockets.keys()].some(socket => socket.readyState === 1); },
    detach() {
      fetchHook.restore();
      if (window.WebSocket === installedWebSocket) window.WebSocket = originalWebSocket;
      openHook.restore();
      sendHook.restore();
      for (const [socket, listener] of sockets) {
        socket.removeEventListener?.('message', listener);
        socket.removeEventListener?.('open', postStatus);
        socket.removeEventListener?.('close', postStatus);
      }
      sockets.clear();
      window.removeEventListener('pageshow', restored);
      window.document?.removeEventListener('prerenderingchange', activated);
    },
  };
}
