import { rawMessage } from '../protocol/read-only-validation.mts';
import { normalizedTimestamp } from '../capture/normalization.mts';
import { normalizeIdentifier } from 'local-authenticated-read-connector/browser-signing';
import { mapPlatformObservation } from './read-only-capture-ingestion.mts';
import { normalizeHistoryPage } from './history-page.mts';

import type { HistoryReadResult, ReadResult } from 'local-authenticated-read-connector/browser-signing';
import type { HistoryPageContext, HistoryProjection } from './history-page.mts';

type ObservationContext = Pick<HistoryPageContext, 'observedAt' | 'creatorPlatformId'>;

const CONVERSATION_KEYS = Object.freeze([
  'id',
  'platform_user_id',
  'display_name',
  'updated_at',
]);
const MESSAGE_KEYS = Object.freeze([
  'id',
  'chat_id',
  'sender_platform_user_id',
  'text',
  'sent_at',
  'direction',
]);

function requireExactRecord(
  record: unknown, keys: readonly string[], label: string, optional: readonly string[] = [],
): asserts record is Record<string, unknown> {
  if (
    typeof record !== 'object'
    || record === null
    || Array.isArray(record)
    || keys.some((key) => !Object.hasOwn(record, key))
    || Object.keys(record).some((key) => !keys.includes(key) && !optional.includes(key))
  ) throw new Error(`Signer returned a non-canonical ${label} item`);
}

function canonicalIdentifier(value: unknown): value is string {
  return typeof value === 'string' && value.length <= 200 && normalizeIdentifier(value) === value;
}

function invalidCanonical(): never {
  throw Object.assign(new Error('Signer returned a non-canonical item'), { code: 'invalid_response' });
}

function normalizedObservation({ eventType, record, observedAt, creatorPlatformId, conversationId }: ObservationContext & {
  record: Record<string, unknown>;
  eventType: 'chat.observed' | 'message.observed';
  conversationId: string | null;
}) {
  const sourcePath = eventType === 'chat.observed'
    ? '/api2/v2/chats'
    : `/api2/v2/chats/${encodeURIComponent(conversationId ?? '')}/messages`;
  const mapped = mapPlatformObservation({
    event_type: eventType,
    observed_at: observedAt,
    source_path: sourcePath,
    creator_platform_user_id: creatorPlatformId,
    context_chat_id: conversationId,
    record,
  });
  if (!mapped.ok) throw new Error(`Signer returned an invalid ${eventType} item`);
  return mapped.change;
}

export function normalizeSignerConversation(record: unknown, context: ObservationContext) {
  requireExactRecord(record, CONVERSATION_KEYS, 'conversation',
    ['head_message_id', 'head_sent_at', 'head_sender_platform_user_id']);
  if (['head_message_id', 'head_sender_platform_user_id'].some(key => Object.hasOwn(record, key) && !canonicalIdentifier(record[key]))
    || (Object.hasOwn(record, 'head_sent_at') && (typeof record.head_sent_at !== 'string'
      || normalizedTimestamp(record.head_sent_at) === null))) invalidCanonical();
  if (!canonicalIdentifier(record.id) || !canonicalIdentifier(record.platform_user_id)
    || (record.display_name !== null && typeof record.display_name !== 'string')
    || (record.updated_at !== null && (typeof record.updated_at !== 'string'
      || normalizedTimestamp(record.updated_at) === null))) invalidCanonical();
  const change = normalizedObservation({
    eventType: 'chat.observed',
    record,
    observedAt: context.observedAt,
    creatorPlatformId: context.creatorPlatformId,
    conversationId: null,
  });
  if (change.type !== 'chat.upsert') invalidCanonical();
  return { type: change.type, chat: change.chat };
}

export function normalizeSignerMessagePage(result: ReadResult | HistoryReadResult, context: HistoryPageContext) {
  return normalizeHistoryPage(result, context, normalizeSignerMessage);
}

export function normalizeSignerMessage(record: unknown, context: HistoryPageContext, projection?: HistoryProjection) {
  requireExactRecord(record, MESSAGE_KEYS, 'message', ['event_kind']);
  if (!canonicalIdentifier(record.id) || !canonicalIdentifier(record.sender_platform_user_id)
    || (record.chat_id !== null && !canonicalIdentifier(record.chat_id))
    || typeof record.text !== 'string' || typeof record.sent_at !== 'string'
    || normalizedTimestamp(record.sent_at) === null) invalidCanonical();
  if (record.chat_id !== null && record.chat_id !== context.conversationId) {
    throw new Error('Signer message does not belong to the requested conversation');
  }
  const inferredDirection = record.sender_platform_user_id === context.creatorPlatformId
    ? 'outbound'
    : 'inbound';
  if (record.direction !== null && record.direction !== inferredDirection) {
    throw new Error('Signer message direction conflicts with the verified creator identity');
  }
  const change = normalizedObservation({
    eventType: 'message.observed',
    record,
    observedAt: context.observedAt,
    creatorPlatformId: context.creatorPlatformId,
    conversationId: context.conversationId,
  });
  if (change.type !== 'message.upsert') invalidCanonical();
  if (projection) {
    const message: unknown = { ...change.message, observation: projection.observation, event_kind: structuredClone(projection.event_kind) };
    rawMessage(message, 'history.message');
    return { type: change.type, message };
  }
  if (record.event_kind != null) {
    const kind = record.event_kind;
    const kindContext = typeof kind === 'object' && 'context' in kind ? kind.context : null;
    if (!kindContext || typeof kindContext !== 'object'
      || !('account_id' in kindContext) || kindContext.account_id !== context.creatorPlatformId
      || !('conversation_id' in kindContext) || kindContext.conversation_id !== context.conversationId) {
      throw new Error('Signer history kind context differs from the authorized read');
    }
    const message: unknown = { ...change.message, event_kind: structuredClone(kind) };
    rawMessage(message, 'history.message');
    return { type: change.type, message };
  }
  return change;
}
