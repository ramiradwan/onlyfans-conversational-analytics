import { CAPTURE_LIMITS, fitsUtf8 } from './capture/limits.mjs';
import { profileLabels } from './capture/profile-labels.mjs';
import { readBoundedJson, parseBoundedJson } from './capture/bounded-json.mjs';
import {
  identifier,
  normalizeChatRecord,
  normalizeMessagePage,
  normalizeMessageRecord,
  previewChatObservation,
  previewMessageObservation,
} from './capture/normalization.mjs';
import {
  CAPTURE_MESSAGE_TYPE,
  CAPTURE_PROTOCOL_VERSION,
  PAGE_CONTROL_MESSAGE_TYPE,
  PAGE_CONTROL_VERSION,
  PAGE_CONTROL_STATUS_TYPE,
  PREVIEW_MESSAGE_TYPE,
  PREVIEW_PROTOCOL_VERSION,
  PROVISIONING_IDENTITY_MESSAGE_TYPE,
  PROVISIONING_IDENTITY_RESET_TYPE,
  PROVISIONING_IDENTITY_VERSION,
} from './capture/envelopes.mjs';

(function installObservationHook() {
  let mode = globalThis.__OFCA_CAPTURE_MODE__;
  if (!['identity', 'preview', 'full'].includes(mode)) return;
  // A compatible observer owns the document for its whole lifetime. Changing
  // consent fences in-flight responses without detaching existing sockets.
  if (globalThis.__OFCA_PAGE_HOOK_CONTROLLER__?.version === CAPTURE_PROTOCOL_VERSION) {
    globalThis.__OFCA_PAGE_HOOK_CONTROLLER__.configure(mode);
    return;
  }
  globalThis.__OFCA_PAGE_HOOK_CONTROLLER__?.stop?.();

  const MAX_PAYLOAD_WRAPPER_DEPTH = 3;
  const PAYLOAD_WRAPPER_KEYS = Object.freeze(['data', 'response', 'result']);
  const targetOrigin = window.location.origin;
  const xhrRequests = new WeakMap();
  const socketListeners = new Set();
  let active = true;
  let forwarding = false;
  let captureGeneration = 0;
  let creatorPlatformUserId = null;
  let creatorLabels = {};
  let lastConfirmedCreatorId = null;
  let socketAccountGeneration = 0;
  let previewCreatorId = null;
  let previewGeneration = 0;
  const pendingPreview = [];
  let pageEpoch = crypto.randomUUID();
  let identityRequestSequence = 0;
  let installedFetch = null;
  let installedWebSocket = null;
  let installedXhrOpen = null;
  let installedXhrSend = null;

  function isRecord(value) {
    return typeof value === 'object' && value !== null && !Array.isArray(value);
  }

  function postPageMessage(message) {
    if (!active || !forwarding) return;
    try {
      window.postMessage(message, targetOrigin);
    } catch (_error) {
      // A non-cloneable value is dropped without logging its contents.
    }
  }

  function postObservation(observation) {
    const sourceEventType = observation.source_path?.startsWith('/api2/')
      ? 'http.response' : 'websocket.message';
    if (observation.record?.text !== undefined
      && !fitsUtf8(observation.record.text, CAPTURE_LIMITS.textBytes)) {
      postDiagnostic(sourceEventType, 'capture_too_large', observation.source_path);
      return;
    }
    if (observation.record?.display_name !== undefined && observation.record.display_name !== null
      && !fitsUtf8(observation.record.display_name, CAPTURE_LIMITS.displayNameBytes)) {
      postDiagnostic(sourceEventType, 'capture_too_large', observation.source_path);
      return;
    }
    postPageMessage({
      type: CAPTURE_MESSAGE_TYPE,
      protocol_version: CAPTURE_PROTOCOL_VERSION,
      observation,
    });
  }

  function postPreview(observation, ownership) {
    if (!forwarding || ownership.captureGeneration !== captureGeneration) return;
    if (observation === null) return;
    if (ownership.previewGeneration !== previewGeneration) return;
    if (previewCreatorId === null) {
      // Retain only bounded, reduced metadata while the page's own identity read completes.
      if (pendingPreview.length < 1000) pendingPreview.push(observation);
      return;
    }
    postPageMessage({
      type: PREVIEW_MESSAGE_TYPE,
      version: PREVIEW_PROTOCOL_VERSION,
      observation: { ...observation, creator_id: previewCreatorId },
    });
  }

  function postProvisioningIdentity(authenticatedProfile) {
    if (!['identity', 'full'].includes(mode)) return;
    postPageMessage({
      type: PROVISIONING_IDENTITY_MESSAGE_TYPE,
      version: PROVISIONING_IDENTITY_VERSION,
      page_epoch: pageEpoch,
      authenticated_profile: authenticatedProfile,
    });
  }

  function postDiagnostic(sourceEventType, code, sourcePath) {
    if (mode !== 'full') return;
    postObservation({
      event_type: 'hook.diagnostic',
      source_event_type: sourceEventType,
      code,
      observed_at: new Date().toISOString(),
      source_path: sourcePath,
    });
  }

  function resolveUrl(input) {
    try {
      const value = typeof input === 'string' || input instanceof URL
        ? String(input)
        : input?.url;
      return typeof value === 'string' ? new URL(value, window.location.href) : null;
    } catch (_error) {
      return null;
    }
  }

  function classifyPath(pathname) {
    if (/^\/api2\/v2\/(?:users\/me|init)\/?$/.test(pathname)) return 'identity';
    if (/^\/api2\/v2\/(?:chats|users\/[^/]+\/chats)\/?$/.test(pathname)) return 'chats';
    if (/^\/api2\/v2\/chats\/[^/]+\/messages\/?$/.test(pathname)) return 'messages';
    return null;
  }

  function requestOwnership() {
    return Object.freeze({
      creatorPlatformUserId,
      pageEpoch,
      previewGeneration,
      captureGeneration,
      forwarding,
    });
  }

  function ownershipIsCurrent(ownership) {
    return ownership?.creatorPlatformUserId === creatorPlatformUserId
      && ownership?.pageEpoch === pageEpoch
      && ownership?.forwarding === true
      && ownership?.captureGeneration === captureGeneration;
  }

  function replaceCreatorIdentity(nextId, updatePreview = true, confirmed = true, labels = {}) {
    const normalized = typeof nextId === 'string' && nextId.length <= 200 ? nextId : null;
    creatorLabels = normalized === null || !confirmed ? {} : profileLabels(labels);
    if (confirmed) {
      if (normalized === null || (lastConfirmedCreatorId !== null && normalized !== lastConfirmedCreatorId)) {
        socketAccountGeneration += 1;
      }
      lastConfirmedCreatorId = normalized;
    }
    if (updatePreview) {
      if (normalized === null || (previewCreatorId !== null && normalized !== previewCreatorId)) {
        previewGeneration += 1;
        pendingPreview.length = 0;
      }
      previewCreatorId = normalized;
      if (normalized !== null) {
        for (const observation of pendingPreview.splice(0)) postPreview(observation, { previewGeneration, captureGeneration });
      }
    }
    if (normalized !== creatorPlatformUserId) {
      creatorPlatformUserId = normalized;
      pageEpoch = crypto.randomUUID();
    }
    if (!confirmed && ['identity', 'full'].includes(mode)) {
      // Unknown document state fences capture without asserting account sign-out.
      postPageMessage({ type: PROVISIONING_IDENTITY_RESET_TYPE,
        version: PROVISIONING_IDENTITY_VERSION, page_epoch: pageEpoch });
    } else if (confirmed) {
      postProvisioningIdentity(normalized === null ? null : { creator_account_id: normalized, ...creatorLabels });
    }
  }

  function withdrawIdentity() {
    identityRequestSequence += 1;
    socketAccountGeneration += 1;
    pageEpoch = crypto.randomUUID();
    replaceCreatorIdentity(null, true, false);
  }

  function observeSessionRefusal(url, status) {
    if (url?.origin === targetOrigin && url.pathname.startsWith('/api2/')
      && classifyPath(url.pathname) !== 'identity' && status === 401) withdrawIdentity();
  }

  function boundedPayloads(value) {
    const pending = [{ value, depth: 0 }];
    const payloads = [];
    const seen = new Set();
    while (pending.length > 0) {
      const candidate = pending.shift();
      if (
        candidate === undefined
        || candidate.depth > MAX_PAYLOAD_WRAPPER_DEPTH
        || (!isRecord(candidate.value) && !Array.isArray(candidate.value))
        || seen.has(candidate.value)
      ) continue;
      seen.add(candidate.value);
      payloads.push(candidate.value);
      if (!isRecord(candidate.value) || candidate.depth === MAX_PAYLOAD_WRAPPER_DEPTH) continue;
      for (const key of PAYLOAD_WRAPPER_KEYS) {
        if (Object.hasOwn(candidate.value, key)) {
          pending.push({ value: candidate.value[key], depth: candidate.depth + 1 });
        }
      }
    }
    return payloads;
  }

  function recordsFrom(value, keys) {
    const payloads = boundedPayloads(value);
    for (const payload of payloads) {
      if (Array.isArray(payload)) {
        const records = payload.filter(isRecord);
        return { recognized: payload.length === 0 || records.length > 0, records };
      }
      for (const key of keys) {
        if (Object.hasOwn(payload, key) && Array.isArray(payload[key])) {
          const records = payload[key].filter(isRecord);
          const dual = keys.includes('messages') && Object.hasOwn(payload, 'list') && Object.hasOwn(payload, 'messages');
          return {
            recognized: payload[key].length === 0 || records.length > 0,
            records,
            // Unmatched partial pages have no validated page-level projection.
            // Preserve row alignment or refuse this fallback entirely.
            aliases: !dual ? null : (key === 'list' && records.length === payload.list.length
              && Array.isArray(payload.messages) && payload.messages.length === records.length
              ? payload.messages : []),
          };
        }
      }
    }
    return { recognized: false, records: [] };
  }

  function chatRecords(body) {
    const extraction = recordsFrom(body, ['list', 'chats', 'items']);
    if (extraction.recognized) return extraction;
    const record = boundedPayloads(body).find((payload) => (
      isRecord(payload) && (isRecord(payload.withUser) || isRecord(payload.with_user))
    ));
    return record === undefined
      ? extraction
      : { recognized: true, records: [record] };
  }

  function messageRecords(body) {
    const extraction = recordsFrom(body, ['list', 'messages', 'items']);
    if (extraction.recognized) return extraction;
    for (const payload of boundedPayloads(body)) {
      if (!isRecord(payload)) continue;
      if (isRecord(payload.message)) return { recognized: true, records: [payload.message] };
      if (
        ('text' in payload || 'body' in payload)
        && ('id' in payload || 'message_id' in payload || 'messageId' in payload)
      ) return { recognized: true, records: [payload] };
    }
    return extraction;
  }

  function contextChatId(pathname) {
    const match = /^\/api2\/v2\/chats\/([^/]+)\/messages\/?$/.exec(pathname);
    if (!match) return null;
    try {
      return identifier(decodeURIComponent(match[1]));
    } catch (_error) {
      return identifier(match[1]);
    }
  }

  function updateCreatorIdentity(pathname, body, requestSequence) {
    if (requestSequence !== identityRequestSequence) return;
    const profile = /^\/api2\/v2\/users\/me\/?$/.test(pathname) ? body : body?.user;
    const accountId = identifier(profile?.id);
    replaceCreatorIdentity(accountId, true, accountId !== null,
      { display_name: profile?.name, username: profile?.username });
  }

  function emitRecords(resource, pathname, body, sourceEventType, ownership, request) {
    if (!forwarding || !ownership.forwarding || ownership.captureGeneration !== captureGeneration) return;
    if (mode === 'identity') return;
    if (mode === 'full' && (!ownershipIsCurrent(ownership)
      || ownership.creatorPlatformUserId === null)) return;
    const extraction = resource === 'chats' ? chatRecords(body) : messageRecords(body);
    if (!extraction.recognized) {
      postDiagnostic(sourceEventType, 'unrecognized_payload', pathname);
      return;
    }
    const observedAt = new Date().toISOString();
    const routeChatId = resource === 'messages' ? contextChatId(pathname) : null;
    const page = resource === 'messages' && mode === 'full' ? normalizeMessagePage({
      ...request, accountId: ownership.creatorPlatformUserId, conversationId: routeChatId, body,
    }) : null;
    for (const [index, rawRecord] of extraction.records.entries()) {
      if (resource === 'chats') {
        postPreview(previewChatObservation(rawRecord, observedAt, previewCreatorId ?? 'pending'), ownership);
        if (mode !== 'full') continue;
        const record = normalizeChatRecord(rawRecord, observedAt);
        if (record === null) continue;
        postObservation({
          event_type: 'chat.observed',
          observed_at: observedAt,
          source_path: pathname,
          creator_platform_user_id: ownership.creatorPlatformUserId,
          context_chat_id: null,
          page_epoch: ownership.pageEpoch,
          record,
        });
        continue;
      }

      postPreview(previewMessageObservation(rawRecord, observedAt, previewCreatorId ?? 'pending', routeChatId), ownership);
      if (mode !== 'full') continue;
      const record = page === null ? normalizeMessageRecord(rawRecord, {
        contextChatId: routeChatId, creatorId: ownership.creatorPlatformUserId,
        alias: extraction.aliases ? (extraction.aliases[index] ?? null) : undefined,
      }) : page[index];
      if (!record) continue;
      postObservation({
        event_type: 'message.observed',
        observed_at: observedAt,
        source_path: pathname,
        creator_platform_user_id: ownership.creatorPlatformUserId,
        context_chat_id: record.chat_id,
        page_epoch: ownership.pageEpoch,
        record,
      });
    }
  }

  function handleResponseBody(url, body, sourceEventType, ownership, identitySequence, request) {
    if (!active) return;
    const resource = classifyPath(url.pathname);
    if (resource === 'identity') {
      updateCreatorIdentity(url.pathname, body, identitySequence);
      return;
    }
    if (resource === 'chats' || resource === 'messages') {
      emitRecords(resource, url.pathname, body, sourceEventType, ownership, { ...request, url });
    }
  }

  async function observeFetchResponse(url, response, ownership, identitySequence, method) {
    try {
      if (response.ok === false) throw new Error('capture_http_error');
      if (classifyPath(url.pathname) === 'messages' && response.url && response.url !== url.href) return;
      handleResponseBody(
        url,
        await readBoundedJson(response.clone(), CAPTURE_LIMITS.responseBytes),
        'http.response',
        ownership,
        identitySequence,
        { method, status: response.status, contentType: response.headers?.get?.('content-type') },
      );
    } catch (_error) {
      if (identitySequence !== null && identitySequence === identityRequestSequence) {
        replaceCreatorIdentity(null, true, response.status === 401 || response.status === 403);
      }
      if (!ownership.forwarding || ownership.captureGeneration !== captureGeneration) return;
      postDiagnostic('http.response', _error?.message === 'capture_response_too_large'
        ? 'capture_too_large' : 'invalid_json', url.pathname);
    }
  }

  function webSocketMessageRecords(frame) {
    if (!isRecord(frame)) return [];
    for (const key of ['api2_chat_message', 'new_message']) {
      if (!Object.hasOwn(frame, key)) continue;
      const extraction = messageRecords(frame[key]);
      if (extraction.recognized) return extraction.records;
    }
    const eventName = String(frame.type ?? frame.event ?? frame.method ?? '').toLowerCase();
    const messageEvents = new Set([
      'new_message',
      'message',
      'message_created',
      'message_updated',
      'messages.new',
      'chat.message',
      'chat_message',
    ]);
    if (!messageEvents.has(eventName)) return [];
    const payload = frame.data ?? frame.payload ?? frame.message ?? frame;
    const extraction = messageRecords(payload);
    return extraction.recognized ? extraction.records : [];
  }

  function webSocketContextChatId(record, frame, creatorId) {
    const explicit = identifier(
      record.chat_id ?? record.chatId ?? record.chat?.id ?? frame.chat_id ?? frame.chatId,
    );
    if (explicit !== null) return explicit;
    const senderId = identifier(
      record.sender_platform_user_id
      ?? record.senderPlatformUserId
      ?? record.sender_id
      ?? record.senderId
      ?? record.fromUser?.id
      ?? record.from_user?.id
      ?? record.sender?.id,
    );
    const recipientId = identifier(
      record.toUser?.id
      ?? record.to_user?.id
      ?? record.recipient?.id
      ?? record.recipient_id
      ?? record.recipientId,
    );
    if (creatorId === null) return null;
    if (senderId !== null && senderId !== creatorId) return senderId;
    return recipientId !== null && recipientId !== creatorId ? recipientId : null;
  }

  const originalWebSocket = window.WebSocket;
  if (typeof originalWebSocket === 'function') {
    installedWebSocket = new Proxy(originalWebSocket, {
      construct(target, argumentsList, newTarget) {
        const socket = Reflect.construct(target, argumentsList, newTarget);
        const url = resolveUrl(argumentsList[0]);
        if (url?.protocol === 'wss:' && url.hostname === 'ws2.onlyfans.com') {
          const socketGeneration = socketAccountGeneration;
          let socketCreatorId = creatorPlatformUserId;
          const listener = (event) => {
            if (!active || !forwarding || mode === 'identity' || typeof event.data !== 'string'
              || socketGeneration !== socketAccountGeneration) return;
            const currentCreator = mode === 'preview' ? previewCreatorId : creatorPlatformUserId;
            if (currentCreator === null && mode === 'full') return;
            if (currentCreator !== null) {
              // A connection opened before the first identity may bind once.
              // A confirmed sign-out/switch permanently retires its generation.
              socketCreatorId ??= currentCreator;
              if (socketCreatorId !== currentCreator) return;
            }
            // Same-document routes retain confirmed ownership and socket authority.
            const ownership = requestOwnership();
            let frame;
            try {
              frame = parseBoundedJson(event.data, CAPTURE_LIMITS.responseBytes);
            } catch (_error) {
              postDiagnostic('websocket.message', _error?.message === 'capture_response_too_large'
                ? 'capture_too_large' : 'invalid_json', url.pathname);
              return;
            }
            const records = webSocketMessageRecords(frame);
            if (records.length === 0) return;
            const observedAt = new Date().toISOString();
            for (const rawRecord of records) {
              postPreview(previewMessageObservation(rawRecord, observedAt, previewCreatorId ?? 'pending',
                webSocketContextChatId(rawRecord, frame, previewCreatorId)), ownership);
              if (mode !== 'full' || ownership.creatorPlatformUserId === null) continue;
              const record = normalizeMessageRecord(rawRecord, {
                creatorId: ownership.creatorPlatformUserId,
                contextChatId: webSocketContextChatId(
                  rawRecord,
                  frame,
                  ownership.creatorPlatformUserId,
                ),
                ownEchoCreatorId: socketCreatorId === ownership.creatorPlatformUserId
                  ? socketCreatorId : null,
              });
              if (record === null) continue;
              postObservation({
                event_type: 'message.observed',
                observed_at: observedAt,
                source_path: url.pathname,
                creator_platform_user_id: ownership.creatorPlatformUserId,
                context_chat_id: record.chat_id,
                page_epoch: ownership.pageEpoch,
                record,
              });
            }
          };
          const statusListener = () => postStatus();
          socket.addEventListener('message', listener);
          socket.addEventListener('open', statusListener);
          socket.addEventListener('close', statusListener);
          socketListeners.add({ socket, listener, statusListener });
        }
        return socket;
      },
    });
    window.WebSocket = installedWebSocket;
  }

  // Snapshot the method before the caller can mutate its options. Do not
  // invoke a method getter a second time on the page's behalf.
  function fetchMethod(input, init) {
    try {
      if (init != null && 'method' in Object(init)) {
        const method = Object.getOwnPropertyDescriptor(init, 'method');
        if (!method || !Object.hasOwn(method, 'value')) return null;
        if (method.value !== undefined) return typeof method.value === 'string' ? method.value.toUpperCase() : null;
      }
      if (typeof input === 'string' || input instanceof URL) return 'GET';
      return typeof Request === 'function' && input instanceof Request ? input.method : null;
    } catch {
      return null;
    }
  }

  const originalFetch = window.fetch;
  if (typeof originalFetch === 'function') {
    installedFetch = async function observedFetch(...args) {
      const url = resolveUrl(args[0]);
      const resource = url?.origin === targetOrigin ? classifyPath(url.pathname) : null;
      const ownership = requestOwnership();
      const method = resource === 'messages' && mode === 'full' ? fetchMethod(args[0], args[1]) : null;
      const identitySequence = resource === 'identity' ? ++identityRequestSequence : null;
      let response;
      try { response = await originalFetch.apply(this, args); }
      catch (error) {
        if (identitySequence !== null && identitySequence === identityRequestSequence) replaceCreatorIdentity(null, true, false);
        throw error;
      }
      if (active) observeSessionRefusal(url, response.status);
      if (
        active
        && resource !== null
        && (mode !== 'identity' || resource === 'identity')
      ) void observeFetchResponse(url, response, ownership, identitySequence, method);
      return response;
    };
    window.fetch = installedFetch;
  }

  const originalXhrOpen = XMLHttpRequest.prototype.open;
  const originalXhrSend = XMLHttpRequest.prototype.send;
  installedXhrOpen = function observedOpen(method, rawUrl, ...rest) {
    xhrRequests.set(this, { url: resolveUrl(rawUrl), method: typeof method === 'string' ? method.toUpperCase() : null });
    return originalXhrOpen.call(this, method, rawUrl, ...rest);
  };
  installedXhrSend = function observedSend(...args) {
    const { url, method } = xhrRequests.get(this) ?? {};
    const resource = url?.origin === targetOrigin ? classifyPath(url.pathname) : null;
    if (
      active
      && url?.origin === targetOrigin && url.pathname.startsWith('/api2/')
    ) {
      const ownership = requestOwnership();
      const identitySequence = resource === 'identity' ? ++identityRequestSequence : null;
      this.addEventListener('loadend', () => {
        if (!active) return;
        observeSessionRefusal(url, this.status);
        if (resource === null || (mode === 'identity' && resource !== 'identity')) return;
        try {
          if (this.status < 200 || this.status >= 300) throw new Error('capture_http_error');
          if (resource === 'messages' && this.responseURL && this.responseURL !== url.href) return;
          const body = parseBoundedJson(this.responseType === 'json'
            ? JSON.stringify(this.response) : this.responseText, CAPTURE_LIMITS.responseBytes);
          handleResponseBody(url, body, 'http.response', ownership, identitySequence, {
            method, status: this.status, contentType: this.getResponseHeader?.('content-type'),
          });
        } catch (_error) {
          if (identitySequence !== null && identitySequence === identityRequestSequence) {
            replaceCreatorIdentity(null, true, this.status === 401 || this.status === 403);
          }
          if (!ownership.forwarding || ownership.captureGeneration !== captureGeneration) return;
          postDiagnostic('http.response', _error?.message === 'capture_response_too_large'
        ? 'capture_too_large' : 'invalid_json', url.pathname);
        }
      }, { once: true });
    }
    return originalXhrSend.apply(this, args);
  };
  XMLHttpRequest.prototype.open = installedXhrOpen;
  XMLHttpRequest.prototype.send = installedXhrSend;

  const restored = (event) => { if (event.persisted) withdrawIdentity(); };
  const activated = () => withdrawIdentity();
  window.addEventListener('pageshow', restored);
  window.document?.addEventListener('prerenderingchange', activated);

  function stop() {
    if (!active) return;
    active = false;
    forwarding = false;
    pendingPreview.length = 0;
    previewCreatorId = null;
    if (installedFetch !== null && window.fetch === installedFetch) window.fetch = originalFetch;
    if (installedWebSocket !== null && window.WebSocket === installedWebSocket) {
      window.WebSocket = originalWebSocket;
    }
    if (XMLHttpRequest.prototype.open === installedXhrOpen) {
      XMLHttpRequest.prototype.open = originalXhrOpen;
    }
    if (XMLHttpRequest.prototype.send === installedXhrSend) {
      XMLHttpRequest.prototype.send = originalXhrSend;
    }
    for (const { socket, listener, statusListener } of socketListeners) {
      socket.removeEventListener?.('message', listener);
      socket.removeEventListener?.('open', statusListener);
      socket.removeEventListener?.('close', statusListener);
    }
    socketListeners.clear();
    window.removeEventListener('message', controlListener);
    window.removeEventListener('pageshow', restored);
    window.document?.removeEventListener('prerenderingchange', activated);
    delete globalThis.__OFCA_CAPTURE_MODE__;
    delete globalThis.__OFCA_PAGE_HOOK_CONTROLLER__;
  }

  function postStatus() {
    window.postMessage({ type: PAGE_CONTROL_STATUS_TYPE, version: PAGE_CONTROL_VERSION,
      status: { mode, active, forwarding, ws2_socket_open: [...socketListeners].some(
        ({ socket }) => socket.readyState === 1,
      ) } }, targetOrigin);
  }

  function controlListener(event) {
    if (event.source !== window || event.origin !== targetOrigin) return;
    const message = event.data;
    if (
      !isRecord(message)
      || Object.keys(message).length !== 3
      || message.type !== PAGE_CONTROL_MESSAGE_TYPE
      || message.version !== PAGE_CONTROL_VERSION
      || !['stop', 'pause', 'resume', 'status', 'refresh_identity', 'reset_identity', 'withdraw_identity'].includes(message.action)
    ) return;
    if (message.action === 'reset_identity') {
      forwarding = false; captureGeneration += 1; previewGeneration += 1; identityRequestSequence += 1;
      socketAccountGeneration += 1; pendingPreview.length = 0; creatorPlatformUserId = null;
      previewCreatorId = null; lastConfirmedCreatorId = null; creatorLabels = {}; pageEpoch = crypto.randomUUID();
    } else if (message.action === 'withdraw_identity') withdrawIdentity();
    else if (message.action === 'stop') stop();
    else if (message.action === 'status') postStatus();
    else if (message.action === 'pause') {
      forwarding = false;
      captureGeneration += 1;
      previewGeneration += 1;
      pendingPreview.length = 0;
    } else if (message.action === 'resume') forwarding = active;
    // A readiness probe before the profile response is not evidence of sign-out.
    // Navigation already removes the worker's old document context.
    else if (forwarding && creatorPlatformUserId !== null) {
      postProvisioningIdentity({ creator_account_id: creatorPlatformUserId, ...creatorLabels });
    } else if (forwarding && creatorPlatformUserId === null && lastConfirmedCreatorId !== null) {
      postPageMessage({ type: PROVISIONING_IDENTITY_RESET_TYPE,
        version: PROVISIONING_IDENTITY_VERSION, page_epoch: pageEpoch });
    }
  }

  window.addEventListener('message', controlListener);
  function configure(nextMode) {
    if (!active || !['identity', 'preview', 'full'].includes(nextMode)) return;
    if (nextMode !== mode) {
      forwarding = false;
      captureGeneration += 1;
      previewGeneration += 1;
      identityRequestSequence += 1;
      pendingPreview.length = 0;
      mode = nextMode;
    }
    postStatus();
  }
  globalThis.__OFCA_PAGE_HOOK_CONTROLLER__ = Object.freeze({
    version: CAPTURE_PROTOCOL_VERSION, get mode() { return mode; }, configure, stop,
  });
  postStatus();
})();
