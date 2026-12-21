import { isMessageObservation } from '../protocol/message-observation.mts';

const exact = (value, keys) => value !== null && typeof value === 'object' && !Array.isArray(value)
  && Reflect.ownKeys(value).length === keys.length
  && keys.every(key => Object.hasOwn(Object.getOwnPropertyDescriptor(value, key) ?? {}, 'value'));

function dense(value, limit) {
  if (!Array.isArray(value) || value.length > limit || Reflect.ownKeys(value).length !== value.length + 1) return false;
  for (let i = 0; i < value.length; i++) {
    if (!Object.hasOwn(Object.getOwnPropertyDescriptor(value, i) ?? {}, 'value')) return false;
  }
  return true;
}

function field(value, name) {
  if (!exact(value, ['present', 'value_type', 'value_token'])) return false;
  if (value.present === false) return value.value_type === null && value.value_token === null;
  if (value.present !== true || !['null', 'string', 'number', 'boolean', 'array', 'object'].includes(value.value_type)) return false;
  if (value.value_token === null) return true;
  return value.value_type === 'string' && (name === 'responseType' ? value.value_token === 'literal-message'
    : ['literal-call_requested', 'literal-call_missed', 'literal-call_approved', 'literal-call_paid',
      'literal-call_ended', 'literal-call_declined', 'literal-call_disconnected'].includes(value.value_token));
}

// Keep the connector's classification. Only its bounded, reviewed vocabulary
// may cross this boundary, never arbitrary page fields or a bare kind index.
function kindTemplate(value) {
  if (!exact(value, ['schema', 'mapping_version', 'evidence_standard', 'client_pin_set_version',
    'kind', 'rule_id', 'evidence_state', 'source_kind_evidence'])
    || value.schema !== 'connector-history-kind/v1' || value.mapping_version !== 'onlyfans-event-kind/0.2.0'
    || value.evidence_standard !== 'client-parity' || value.client_pin_set_version !== 'onlyfans-client-parity-pins/2026-10-04.1'
    || !['human_message', 'non_message_event', 'unknown'].includes(value.kind)) return false;
  if (value.kind === 'unknown') {
    if (!['U-UNAVAILABLE', 'U-CONFLICT', 'U-SCOPE', 'U-RESPONSE', 'U-SYSTEM'].includes(value.rule_id)
      || !['missing', 'unsupported', 'unavailable', 'conflicting', 'out_of_scope'].includes(value.evidence_state)) return false;
  } else if (value.evidence_state !== 'supported'
    || value.rule_id !== (value.kind === 'human_message' ? 'CP-H1' : 'CP-S1')) return false;
  const source = value.source_kind_evidence;
  if (!exact(source, ['availability', 'representations', 'alias_comparisons'])
    || !exact(source.alias_comparisons, ['responseType', 'systemType'])
    || !Object.values(source.alias_comparisons).every(state => ['not-applicable', 'equal', 'different', 'indeterminate'].includes(state))
    || !dense(source.representations, 2)) return false;
  const rows = source.representations;
  if (source.availability === 'unavailable') return rows.length === 0 && value.kind === 'unknown';
  return source.availability === 'available' && [1, 2].includes(rows.length)
    && rows.every((item, index) => exact(item, ['root', 'fields'])
      && item.root === (index === 0 ? 'list' : 'messages')
      && exact(item.fields, ['responseType', 'systemType'])
      && field(item.fields.responseType, 'responseType') && field(item.fields.systemType, 'systemType'));
}

function metadata(row, source) {
  if (!dense(row.reply, 2)) return null;
  const targetTooLong = row.reply.length === 2 && row.reply[0] === 'ref'
    && typeof row.reply[1] === 'string' && row.reply[1].length > 200;
  const observation = {
    v: 1,
    sources: [source],
    basis: row.basis,
    media_count: row.mediaCount,
    is_from_queue: row.isFromQueue,
    changed_at: typeof row.changedAt === 'string' && row.changedAt.startsWith('0000-') ? 'unsupported' : row.changedAt,
    reply: targetTooLong ? ['unsupported'] : row.reply,
  };
  return isMessageObservation(observation, row.id) ? { ...observation, reply: [...observation.reply] } : null;
}

// The optional projection must match the accepted page as a whole. A failed
// projection cannot attach a different row's evidence or trigger another read.
/**
 * @param {unknown} history
 * @param {readonly { id: string, chat_id: string | null }[]} items
 * @param {{source: string, accountId: string, conversationId: string, generationId?: string | null}} context
 */
export function projectHistory(history, items, { source, accountId, conversationId, generationId = null }) {
  const single = source === 'passive-message';
  if (!exact(history, ['schema', 'source', 'context', 'kinds', 'items'])
    || history.schema !== 'connector-history/v1' || history.source !== source
    || !dense(history.items, 100) || history.items.length !== items.length
    || !dense(history.kinds, items.length)) return null;
  const { context, kinds } = history;
  if (!exact(context, ['account_id', 'conversation_id', 'generation_id', 'method', 'endpoint', 'surface'])
    || context.account_id !== accountId || context.conversation_id !== conversationId
    || context.generation_id !== generationId
    || context.method !== (single ? null : 'GET')
    || context.endpoint !== (single ? null : '/api2/v2/chats/{id}/messages')
    || (single ? context.surface !== 'passive-message' || items.length !== 1 || kinds.length !== 0
      : !['native-rest-message-page', 'reduced-message-page'].includes(context.surface))
    || !kinds.every(kindTemplate)) return null;
  const result = [];
  for (const [index, item] of items.entries()) {
    const row = history.items[index];
    if (!exact(row, ['id', 'kind', 'direction', 'basis', 'conflict', 'mediaCount', 'isFromQueue', 'changedAt', 'reply'])
      || row.id !== item.id || item.chat_id !== conversationId
      || ![null, 'inbound', 'outbound'].includes(row.direction) || typeof row.conflict !== 'boolean'
      || (single ? row.kind !== null : !Number.isInteger(row.kind) || row.kind < 0 || row.kind >= kinds.length)) return null;
    const observation = metadata(row, source);
    if (!observation) return null;
    result.push({
      direction: row.direction,
      conflict: row.conflict,
      observation,
      ...(source === 'authenticated-history' ? { event_kind: { ...kinds[row.kind], context } } : {}),
    });
  }
  return result;
}
