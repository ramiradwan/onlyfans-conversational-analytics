import { normalizeObservedHistory, normalizeObservedMessage, type CanonicalMessage, type MessagePageParameters } from 'local-authenticated-read-connector/observations';
import { isRecord } from '../contracts/values.mts';
import type { ChatRecord, MessageRecord, PreviewObservation } from './envelopes.mts';
import { projectHistory, type ProjectedRow } from './history-observation.mts';

function firstDefined(record: unknown, paths: readonly (readonly string[])[]): unknown {
  for (const path of paths) {
    let value = record;
    for (const segment of path) {
      if (!isRecord(value) || !Object.hasOwn(value, segment)) {
        value = undefined;
        break;
      }
      value = value[segment];
    }
    if (value !== undefined && value !== null) return value;
  }
  return undefined;
}

export function identifier(value: unknown) {
  if (typeof value === 'string' && value.length <= 200 && value.trim().length > 0) return value.trim();
  if (typeof value === 'number' && Number.isSafeInteger(value) && value >= 0) return String(value);
  return null;
}

export function normalizedTimestamp(value: unknown) {
  let milliseconds;
  if (typeof value === 'number' && Number.isFinite(value)) {
    milliseconds = Math.abs(value) < 1_000_000_000_000 ? value * 1000 : value;
  } else if (
    typeof value === 'string'
    && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/.test(value)
  ) {
    milliseconds = Date.parse(value);
  } else {
    return null;
  }
  if (!Number.isFinite(milliseconds)) return null;
  try {
    return new Date(milliseconds).toISOString();
  } catch {
    return null;
  }
}

export function messageDirection(record: unknown, senderId: string | null): MessageRecord['direction'] | null {
  const counterpartyId = identifier(firstDefined(record, [['chatUserId']]));
  if (senderId === null || counterpartyId === null) return null;
  return senderId === counterpartyId ? 'inbound' : 'outbound';
}

/**
 * Display-name aliases in the precedence the authenticated read connector
 * applies to full upstream conversation objects. Passive capture and signer
 * history read the same conversations, so a different precedence here resolves
 * a different display_name for one chat and the account merge rejects the
 * second observation as material_conflict.
 */
export const CHAT_DISPLAY_NAME_ALIASES = Object.freeze([
  ['display_name'],
  ['displayName'],
  ['withUser', 'displayName'],
  ['withUser', 'name'],
  ['withUser', 'username'],
  ['with_user', 'displayName'],
  ['with_user', 'name'],
  ['with_user', 'username'],
  ['user', 'displayName'],
  ['user', 'name'],
  ['user', 'username'],
]);

/** Reduce a platform chat record to the only fields allowed across the page boundary. */
export function normalizeChatRecord(record: unknown): ChatRecord | null {
  if (!isRecord(record)) return null;
  const chatId = identifier(firstDefined(record, [
    ['chat_id'],
    ['chatId'],
    ['id'],
    ['withUser', 'id'],
    ['with_user', 'id'],
  ]));
  const platformUserId = identifier(firstDefined(record, [
    ['platform_user_id'],
    ['platformUserId'],
    ['withUser', 'id'],
    ['with_user', 'id'],
    ['user', 'id'],
  ]));
  const rawDisplayName = firstDefined(record, CHAT_DISPLAY_NAME_ALIASES);
  const displayName = typeof rawDisplayName === 'string' && rawDisplayName.length > 0
    ? rawDisplayName
    : null;
  const updatedAt = normalizedTimestamp(firstDefined(record, [
    ['updated_at'],
    ['updatedAt'],
    ['changedAt'],
    ['lastMessage', 'createdAt'],
    ['last_message', 'created_at'],
  ]));
  if (chatId === null || platformUserId === null) return null;
  return {
    chat_id: chatId,
    platform_user_id: platformUserId,
    display_name: displayName,
    updated_at: updatedAt,
  };
}

// This narrow socket-only exception has no directly observed sender. Never
// manufacture a connector record from the recipient or attach its metadata.
function ownEcho(record: Record<string, unknown>, chatId: string, creatorId: string): MessageRecord | null {
  if (!creatorId || ['sender_platform_user_id', 'senderPlatformUserId', 'sender_id', 'senderId',
    'fromUser', 'from_user', 'sender', 'author'].some((key) => Object.hasOwn(record, key))) return null;
  const recipientId = identifier(firstDefined(record, [
    ['toUser', 'id'], ['to_user', 'id'], ['recipient', 'id'], ['recipient_id'], ['recipientId'],
  ]));
  if (!recipientId || recipientId === creatorId || chatId !== recipientId) return null;
  const messageId = identifier(firstDefined(record, [
    ['message_id'],
    ['messageId'],
    ['id'],
  ]));
  const text = firstDefined(record, [['text'], ['body']]);
  const sentAt = normalizedTimestamp(firstDefined(record, [
    ['sent_at'],
    ['sentAt'],
    ['created_at'],
    ['createdAt'],
    ['postedAt'],
  ]));
  if (messageId === null || typeof text !== 'string' || sentAt === null) return null;
  return {
    message_id: messageId,
    chat_id: chatId,
    sender_platform_user_id: creatorId,
    text,
    sent_at: sentAt,
    direction: 'outbound',
  };
}

function passiveRecord(item: CanonicalMessage, row: ProjectedRow | undefined, accountId: string): MessageRecord | null {
  const self = item.sender_platform_user_id === accountId;
  const direction = row ? row.direction : item.direction ?? (self ? 'outbound' : null);
  if (row?.conflict || row?.observation.basis === 'unknown' || direction !== (self ? 'outbound' : 'inbound')
    || !identifier(item.id) || !identifier(item.sender_platform_user_id) || item.chat_id === null || !identifier(item.chat_id)) return null;
  return {
    message_id: item.id,
    chat_id: item.chat_id,
    sender_platform_user_id: item.sender_platform_user_id,
    text: item.text,
    sent_at: item.sent_at,
    direction,
    ...(row ? { observation: row.observation } : {}),
  };
}

interface MessageContext {
  contextChatId?: string | null;
  creatorId?: string | null;
  ownEchoCreatorId?: string | null;
  alias?: unknown;
}

export function normalizeMessageRecord(record: unknown, {
  contextChatId, creatorId, ownEchoCreatorId = null, alias,
}: MessageContext = {}): MessageRecord | null {
  const accountId = identifier(creatorId);
  const conversationId = identifier(contextChatId);
  if (!isRecord(record) || !accountId || !conversationId) return null;
  // An author label alone never established a socket sender in this transport.
  if (Object.hasOwn(record, 'author') && !['sender_platform_user_id', 'senderPlatformUserId',
    'sender_id', 'senderId', 'fromUser', 'from_user', 'sender'].some(key => Object.hasOwn(record, key))) return null;
  if (ownEchoCreatorId === accountId) {
    const echo = ownEcho(record, conversationId, accountId);
    if (echo) return echo;
  }
  try {
    const result = normalizeObservedMessage({ accountId, conversationId, record });
    if (!result) return null;
    const rows = projectHistory(result.history, [result.data], { source: 'passive-message', accountId, conversationId });
    const primary = passiveRecord(result.data, rows?.[0], accountId);
    if (!primary || alias === undefined) return primary;
    const other = normalizeMessageRecord(alias, { contextChatId: conversationId, creatorId: accountId });
    if (!other || (['message_id', 'chat_id', 'sender_platform_user_id', 'direction', 'sent_at', 'text'] as const)
      .some(key => primary[key] !== other[key])) return null;
    const a = primary.observation;
    const b = other.observation;
    if (!a || !b) {
      delete primary.observation;
      return primary;
    }
    // Two representations of one observation must agree. Neither is a
    // later read capable of enriching a missing value on the other.
    for (const key of ['media_count', 'is_from_queue', 'changed_at'] as const) {
      if (a[key] !== b[key]) a[key] = 'conflict';
    }
    if (a.reply[0] !== b.reply[0] || a.reply[1] !== b.reply[1]) a.reply = ['conflict'];
    if (a.basis !== b.basis) a.basis = 'unknown';
    return primary;
  } catch {
    return null;
  }
}

// Only qualify a page when its actual request scope is available. A partial
// response or an address the connector would not build supplies individual rows.
export interface ObservedRequest {
  method: string | null;
  url: URL;
  status: number;
  contentType: string | null;
}

export function normalizeMessagePage({ accountId, conversationId, method, url, status, contentType, body }:
  ObservedRequest & { accountId: string; conversationId: string | null; body: unknown }) {
  if (method !== 'GET' || !isRecord(body) || !conversationId
    || !(Object.hasOwn(body, 'hasMore') || Object.hasOwn(body, 'next_cursor'))) return null;
  const query: NonNullable<MessagePageParameters['query']> = {};
  if (url.searchParams.has('limit')) query.limit = Number(url.searchParams.get('limit'));
  if (url.searchParams.has('offset')) query.cursor = url.searchParams.get('offset');
  // The connector's cursor for the messages below `id`. The connector compares it with the address.
  if (url.searchParams.has('id')) query.cursor = `msg1.${conversationId}.${url.searchParams.get('id')}`;
  try {
    const page = normalizeObservedHistory({
      accountId, parameters: { conversationId, query }, method, url: url.href, status, contentType: contentType ?? '', body,
    });
    // A matched but rejected page must not be reinterpreted one row at a time.
    if (!page.success) return [];
    const rows = projectHistory(page.history, page.data.items, { source: 'passive-history', accountId, conversationId });
    return page.data.items.map((item, index) => passiveRecord(item, rows?.[index], accountId));
  } catch {
    return null;
  }
}

/** Transient IDs are used only to derive local deduplication tokens; no text is emitted. */
export function previewMessageObservation(record: unknown, observedAt: string, creatorId: string,
  contextChatId: string | null): PreviewObservation | null {
  const normalized = normalizedTimestamp(observedAt);
  const accountId = identifier(creatorId);
  if (!isRecord(record) || normalized === null || accountId === null) return null;
  const recordId = identifier(firstDefined(record, [['message_id'], ['messageId'], ['id']]));
  const chatId = identifier(firstDefined(record, [['chat_id'], ['chatId'], ['chat', 'id'], ['chatUserId']]))
    ?? identifier(contextChatId);
  const activityAt = normalizedTimestamp(firstDefined(record, [
    ['sent_at'], ['sentAt'], ['created_at'], ['createdAt'], ['postedAt'],
  ]));
  if (recordId === null || chatId === null || activityAt === null) return null;
  const senderId = identifier(firstDefined(record, [
    ['sender_platform_user_id'],
    ['senderPlatformUserId'],
    ['sender_id'],
    ['senderId'],
    ['fromUser', 'id'],
    ['from_user', 'id'],
    ['sender', 'id'],
  ]));
  return {
    kind: 'message',
    observed_at: normalized,
    activity_at: activityAt,
    creator_id: accountId,
    record_id: recordId,
    chat_id: chatId,
    direction: messageDirection(record, senderId) ?? 'unknown',
  };
}

export function previewChatObservation(record: unknown, observedAt: string, creatorId: string): PreviewObservation | null {
  const accountId = identifier(creatorId);
  if (!isRecord(record)) return null;
  const normalized = normalizedTimestamp(observedAt);
  const recordId = identifier(firstDefined(record, [['chat_id'], ['chatId'], ['id'], ['withUser', 'id'], ['with_user', 'id']]));
  const activityAt = normalizedTimestamp(firstDefined(record, [
    ['lastMessage', 'createdAt'], ['last_message', 'created_at'], ['updated_at'], ['updatedAt'], ['changedAt'],
  ]));
  return normalized === null || recordId === null || accountId === null || activityAt === null ? null : {
    kind: 'chat',
    observed_at: normalized,
    activity_at: activityAt,
    creator_id: accountId,
    record_id: recordId,
  };
}
