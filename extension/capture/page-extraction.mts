import { identifier } from './normalization.mts';
import { isRecord } from '../contracts/values.mts';

const MAX_PAYLOAD_WRAPPER_DEPTH = 3;
const PAYLOAD_WRAPPER_KEYS = Object.freeze(['data', 'response', 'result']);

interface Extraction {
  recognized: boolean;
  records: Record<string, unknown>[];
  aliases?: unknown[] | null;
}

function isList(value: unknown): value is unknown[] {
  return Array.isArray(value);
}

function boundedPayloads(value: unknown) {
  const pending = [{ value, depth: 0 }];
  const payloads: (Record<string, unknown> | unknown[])[] = [];
  const seen = new Set<object>();
  while (pending.length > 0) {
    const candidate = pending.shift();
    if (
      candidate === undefined
      || candidate.depth > MAX_PAYLOAD_WRAPPER_DEPTH
      || (!isRecord(candidate.value) && !isList(candidate.value))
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

function recordsFrom(value: unknown, keys: string[]): Extraction {
  const payloads = boundedPayloads(value);
  for (const payload of payloads) {
    if (isList(payload)) {
      const records = payload.filter(isRecord);
      return { recognized: payload.length === 0 || records.length > 0, records };
    }
    for (const key of keys) {
      if (Object.hasOwn(payload, key) && isList(payload[key])) {
        const records = payload[key].filter(isRecord);
        const dual = keys.includes('messages') && Object.hasOwn(payload, 'list') && Object.hasOwn(payload, 'messages');
        return {
          recognized: payload[key].length === 0 || records.length > 0,
          records,
          // Unmatched partial pages have no validated page-level projection.
          // Preserve row alignment or refuse this fallback entirely.
          aliases: !dual ? null : (key === 'list' && records.length === payload[key].length
            && isList(payload.messages) && payload.messages.length === records.length
            ? payload.messages : []),
        };
      }
    }
  }
  return { recognized: false, records: [] };
}

export function chatRecords(body: unknown): Extraction {
  const extraction = recordsFrom(body, ['list', 'chats', 'items']);
  if (extraction.recognized) return extraction;
  const record = boundedPayloads(body).find((payload): payload is Record<string, unknown> => (
    isRecord(payload) && (isRecord(payload.withUser) || isRecord(payload.with_user))
  ));
  return record === undefined
    ? extraction
    : { recognized: true, records: [record] };
}

export function messageRecords(body: unknown): Extraction {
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

export function webSocketMessageRecords(frame: Record<string, unknown>) {
  for (const key of ['api2_chat_message', 'new_message']) {
    if (!Object.hasOwn(frame, key)) continue;
    const extraction = messageRecords(frame[key]);
    if (extraction.recognized) return extraction.records;
  }
  const event = frame.type ?? frame.event ?? frame.method;
  if (typeof event !== 'string') return [];
  const eventName = event.toLowerCase();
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

function nestedId(value: unknown) {
  return isRecord(value) ? value.id : undefined;
}

export function webSocketContextChatId(
  record: Record<string, unknown>, frame: Record<string, unknown>, creatorId: string | null,
) {
  const explicit = identifier(
    record.chat_id ?? record.chatId ?? nestedId(record.chat) ?? frame.chat_id ?? frame.chatId,
  );
  if (explicit !== null) return explicit;
  const senderId = identifier(
    record.sender_platform_user_id
    ?? record.senderPlatformUserId
    ?? record.sender_id
    ?? record.senderId
    ?? nestedId(record.fromUser)
    ?? nestedId(record.from_user)
    ?? nestedId(record.sender),
  );
  const recipientId = identifier(
    nestedId(record.toUser)
    ?? nestedId(record.to_user)
    ?? nestedId(record.recipient)
    ?? record.recipient_id
    ?? record.recipientId,
  );
  if (creatorId === null) return null;
  if (senderId !== null && senderId !== creatorId) return senderId;
  return recipientId !== null && recipientId !== creatorId ? recipientId : null;
}
