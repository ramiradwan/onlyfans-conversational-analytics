import { encodeMessageContinuation } from 'local-authenticated-read-connector/browser-signing';
import type { CanonicalMessage, HistoryReadResult, ReadResult } from 'local-authenticated-read-connector/browser-signing';
import { projectHistory } from '../capture/history-observation.mts';

// The largest safe integer. The page below it holds the newest messages while every message ID stays under it.
const ABOVE_NEWEST_MESSAGE = '9007199254740991';

export interface HistoryPageContext {
  observedAt: string;
  creatorPlatformId: string;
  conversationId: string;
  counterpartyId?: string | null | undefined;
}

export interface HistoryProjection {
  conflict: boolean;
  direction: CanonicalMessage['direction'];
  observation: { basis: unknown };
  event_kind?: unknown;
}

export function historyReadOptions(counterpartyId?: string | null) {
  return {
    historyEvidence: 'connector-history/v1' as const,
    ...(counterpartyId == null ? {} : { counterpartyId }),
  };
}

/**
 * The position a message request asks for. OnlyFans clears the unread mark of a chat
 * when a request names no message, so any other cursor is refused before it is sent.
 */
export function messagePageCursor(conversationId: string, stored: string | null) {
  try {
    const cursor = encodeMessageContinuation(conversationId,
      stored === null ? ABOVE_NEWEST_MESSAGE : stored.slice(stored.lastIndexOf('.') + 1));
    if (stored === null || stored === cursor) return cursor;
  } catch { /* Refused below. */ }
  throw Object.assign(new Error('Message cursor does not belong to this chat'), { code: 'invalid_request' });
}

function invalidPage(): never {
  throw Object.assign(new Error('Invalid authenticated history page'), { code: 'invalid_signer_page' });
}

// A missing projection is recoverable. An ambiguous participant cannot produce a required direction.
export function normalizeHistoryPage<T>(
  result: ReadResult | HistoryReadResult,
  context: HistoryPageContext,
  normalize: (record: unknown, context: HistoryPageContext, projection?: HistoryProjection) => T,
): T[] {
  const { creatorPlatformId, conversationId, counterpartyId } = context;
  if (result?.success !== true || result.operation !== 'message-page') invalidPage();
  const items = result.data?.items;
  if (!Array.isArray(items) || items.length > 100) invalidPage();
  // Some one-page adapters supply only canonical records with inline kinds.
  if (!Object.hasOwn(result, 'schema') && !Object.hasOwn(result, 'history')) {
    return Array.from(items, item => normalize(item, context));
  }
  if (result.schema !== 'browser-signing-read/v3' || !Object.hasOwn(result, 'history')
    || typeof result.generation_id !== 'string' || !result.generation_id || result.generation_id.length > 256
    || !Array.from(items).every(item => item?.chat_id === conversationId && !Object.hasOwn(item, 'event_kind'))) invalidPage();
  const projected: HistoryProjection[] | null = projectHistory(result.history, items, {
    source: 'authenticated-history', accountId: creatorPlatformId, conversationId, generationId: result.generation_id,
  });
  return items.map((item, index) => {
    const row = projected?.[index];
    const sender = item.sender_platform_user_id;
    const self = sender === creatorPlatformId;
    if ((!self && counterpartyId != null && sender !== counterpartyId)
      || (row && (row.conflict || row.direction !== (self ? 'outbound' : 'inbound') || row.observation.basis === 'unknown'))
      || (!row && !self && sender !== counterpartyId && item.direction === null)) invalidPage();
    return normalize(item, context, row);
  });
}
