import { projectHistory } from '../capture/history-observation.mjs';

export function historyReadOptions(counterpartyId) {
  return {
    historyEvidence: 'connector-history/v1',
    ...(counterpartyId == null ? {} : { counterpartyId }),
  };
}

function invalidPage() {
  throw Object.assign(new Error('Invalid authenticated history page'), { code: 'invalid_signer_page' });
}

// Keep validation common to both worker variants. A missing projection is
// recoverable. An ambiguous participant cannot produce a required direction.
export function normalizeHistoryPage(result, context, normalize) {
  const { creatorPlatformId, conversationId, counterpartyId } = context;
  const items = result?.data?.items;
  if (result?.success !== true || result.operation !== 'message-page' || !Array.isArray(items)
    || items.length > 100) invalidPage();
  // Some one-page adapters supply only canonical records with inline kinds.
  if (!Object.hasOwn(result, 'schema') && !Object.hasOwn(result, 'history')) {
    return Array.from(items, item => normalize(item, context));
  }
  if (result.schema !== 'browser-signing-read/v3' || !Object.hasOwn(result, 'history')
    || typeof result.generation_id !== 'string' || !result.generation_id || result.generation_id.length > 256
    || !Array.from(items).every(item => item?.chat_id === conversationId && !Object.hasOwn(item, 'event_kind'))) invalidPage();
  const projected = projectHistory(result.history, items, {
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
