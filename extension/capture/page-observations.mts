import { parseBoundedJson } from './bounded-json.mts';
import {
  CAPTURE_MESSAGE_TYPE,
  CAPTURE_PROTOCOL_VERSION,
  type CaptureObservation,
  type DiagnosticObservation,
  type MessageRecord,
} from './envelopes.mts';
import { CAPTURE_LIMITS, fitsUtf8 } from './limits.mts';
import {
  normalizeChatRecord, normalizeMessagePage, normalizeMessageRecord,
  previewChatObservation, previewMessageObservation, type ObservedRequest,
} from './normalization.mts';
import { chatRecords, messageRecords, webSocketContextChatId, webSocketMessageRecords } from './page-extraction.mts';
import type { Ownership, PageIdentity } from './page-identity.mts';
import { classifyPath, contextChatId } from './page-resources.mts';
import { isRecord } from '../contracts/values.mts';

export interface RequestScope {
  resource: ReturnType<typeof classifyPath>;
  url: URL;
  method: string | null;
  ownership: Ownership;
  identitySequence: number | null;
}

function diagnosticCode(error: unknown) {
  return isRecord(error) && error.message === 'capture_response_too_large' ? 'capture_too_large' : 'invalid_json';
}

export function createPageObservations(identity: PageIdentity) {
  function postObservation(observation: CaptureObservation) {
    const source = observation.source_path.startsWith('/api2/') ? 'http.response' : 'websocket.message';
    if ((observation.event_type === 'message.observed'
      && !fitsUtf8(observation.record.text, CAPTURE_LIMITS.textBytes))
      || (observation.event_type === 'chat.observed' && observation.record.display_name !== null
        && !fitsUtf8(observation.record.display_name, CAPTURE_LIMITS.displayNameBytes))) {
      postDiagnostic(source, 'capture_too_large', observation.source_path);
      return;
    }
    identity.postPageMessage({ type: CAPTURE_MESSAGE_TYPE, protocol_version: CAPTURE_PROTOCOL_VERSION, observation });
  }

  function postDiagnostic(source: DiagnosticObservation['source_event_type'],
    code: DiagnosticObservation['code'], path: string) {
    if (identity.mode !== 'full') return;
    postObservation({
      event_type: 'hook.diagnostic',
      source_event_type: source,
      code,
      observed_at: new Date().toISOString(),
      source_path: path,
    });
  }

  function postMessageRecord(record: MessageRecord | null | undefined, ownership: Ownership,
    observedAt: string, pathname: string) {
    if (!record) return;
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

  function emitRecords(resource: 'chats' | 'messages', body: unknown, ownership: Ownership, request: ObservedRequest) {
    if (!identity.canReadMessages(ownership)) return;
    const creatorId = ownership.creatorPlatformUserId;
    const { pathname } = request.url;
    const extraction = resource === 'chats' ? chatRecords(body) : messageRecords(body);
    if (!extraction.recognized) {
      postDiagnostic('http.response', 'unrecognized_payload', pathname);
      return;
    }
    const observedAt = new Date().toISOString();
    const routeChatId = resource === 'messages' ? contextChatId(pathname) : null;
    const page = resource === 'messages' && identity.mode === 'full' && creatorId !== null
      ? normalizeMessagePage({ ...request, accountId: creatorId, conversationId: routeChatId, body }) : null;
    for (const [index, raw] of extraction.records.entries()) {
      // Preview projects identifiers and timestamps only, even before identity resolves.
      const previewId = identity.previewCreatorId ?? 'pending';
      identity.postPreview(resource === 'chats'
        ? previewChatObservation(raw, observedAt, previewId)
        : previewMessageObservation(raw, observedAt, previewId, routeChatId), ownership);
      if (identity.mode !== 'full') continue;
      if (resource === 'chats') {
        const record = normalizeChatRecord(raw);
        if (record === null) continue;
        postObservation({
          event_type: 'chat.observed',
          observed_at: observedAt,
          source_path: pathname,
          creator_platform_user_id: creatorId,
          context_chat_id: null,
          page_epoch: ownership.pageEpoch,
          record,
        });
      } else {
        const record = page === null ? normalizeMessageRecord(raw, {
          contextChatId: routeChatId, creatorId,
          alias: extraction.aliases ? (extraction.aliases[index] ?? null) : undefined,
        }) : page[index];
        postMessageRecord(record, ownership, observedAt, pathname);
      }
    }
  }

  function socketListener(url: URL) {
    const admit = identity.bindSocket();
    return (event: MessageEvent<unknown>) => {
      if (typeof event.data !== 'string') return;
      const owner = admit();
      if (!owner) return;
      const { ownership, socketCreatorId } = owner;
      let frame: unknown;
      try {
        frame = parseBoundedJson(event.data, CAPTURE_LIMITS.responseBytes);
      } catch (error) {
        postDiagnostic('websocket.message', diagnosticCode(error), url.pathname);
        return;
      }
      if (!isRecord(frame)) return;
      const observedAt = new Date().toISOString();
      for (const raw of webSocketMessageRecords(frame)) {
        const previewId = identity.previewCreatorId;
        identity.postPreview(previewMessageObservation(raw, observedAt, previewId ?? 'pending',
          webSocketContextChatId(raw, frame, previewId)), ownership);
        const creatorId = ownership.creatorPlatformUserId;
        if (identity.mode !== 'full' || creatorId === null) continue;
        const record = normalizeMessageRecord(raw, {
          creatorId, contextChatId: webSocketContextChatId(raw, frame, creatorId),
          ownEchoCreatorId: socketCreatorId === creatorId ? socketCreatorId : null,
        });
        postMessageRecord(record, ownership, observedAt, url.pathname);
      }
    };
  }

  return {
    socketListener,
    begin(url: URL, method: string | null): RequestScope {
      const resource = classifyPath(url.pathname);
      return { resource, url, method, ownership: identity.requestOwnership(),
        identitySequence: resource === 'identity' ? identity.startIdentityRead() : null };
    },
    shouldRead(scope: RequestScope, status?: number) {
      if (!identity.active) return false;
      // Account changes during pause still determine who owns the next responses.
      if (scope.resource === 'identity') return identity.currentIdentityRead(scope.identitySequence);
      if (status === 401) identity.withdrawIdentity();
      return scope.resource !== null && identity.canReadMessages(scope.ownership);
    },
    failure(scope: RequestScope, status: number, error: unknown) {
      if (scope.resource === 'identity') return identity.failIdentity(scope.identitySequence, status);
      if (!identity.canReadMessages(scope.ownership)) return;
      postDiagnostic('http.response', diagnosticCode(error), scope.url.pathname);
    },
    response(scope: RequestScope, body: unknown, status: number, contentType: string | null) {
      if (!identity.active) return;
      const { url, resource, ownership, identitySequence, method } = scope;
      if (resource === 'identity') identity.updateCreatorIdentity(url.pathname, body, identitySequence, ownership);
      else if (resource) emitRecords(resource, body, ownership, { url, method, status, contentType });
    },
  };
}
