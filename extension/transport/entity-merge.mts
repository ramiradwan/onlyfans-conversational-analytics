import { isMessageObservation, mergeObservation } from '../protocol/message-observation.mts';
import type { CoverageEvidence, RawIngestChange, RawMessage } from '../protocol/read-only-validation.mts';
import type {
  ChatMaterial, IngestionTransaction, MessageMaterial, MessageReceipt, MessageTombstone,
} from './ingestion-types.mts';

type MergeResult<T> = { action: 'insert' | 'replace' | 'noop'; value: T };
type MessageInput = (RawMessage & { tombstone?: false }) | MessageTombstone;
type Comparison = Pick<IngestionTransaction, 'messageComparison'>;
type Entity = { kind: 'chat'; id: string; value: ChatMaterial }
  | { kind: 'message'; id: string; value: MessageInput }
  | { kind: 'coverage_evidence'; id: null; value: CoverageEvidence };

export class InvariantViolation extends Error {
  readonly code: string;

  constructor(code: string, detail: string) {
    super(detail);
    this.name = 'InvariantViolation';
    this.code = code;
  }
}

const clone = <T,>(value: T) => structuredClone(value);

function isObject(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object';
}

function canonical(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(canonical);
  if (isObject(value)) {
    return Object.fromEntries(
      Object.keys(value)
        .filter((key) => !['origin', 'observed_at', 'source_seq'].includes(key))
        .sort()
        .map((key) => [key, canonical(value[key])]),
    );
  }
  return value;
}

export function normalizedMaterialEqual(left: unknown, right: unknown) {
  return JSON.stringify(canonical(left)) === JSON.stringify(canonical(right));
}

function requireEntityId<Key extends 'chat_id' | 'message_id'>(entity: Record<Key, string>, key: Key, label: string) {
  const value = entity?.[key];
  if (typeof value !== 'string' || value.length === 0) {
    throw new InvariantViolation('invalid_entity', `${label} requires ${key}`);
  }
  return value;
}

function messageTombstone(entity: MessageTombstone, fallbackChatId: string | null = null) {
  const messageId = requireEntityId(entity, 'message_id', 'Message tombstone');
  const chatId = entity?.chat_id ?? fallbackChatId;
  if (typeof chatId !== 'string' || chatId.length === 0) {
    throw new InvariantViolation('invalid_entity', `Message tombstone ${messageId} requires chat_id`);
  }
  return { message_id: messageId, chat_id: chatId, tombstone: true } as const;
}

/**
 * Applies the account-level chat merge contract. The result is deliberately
 * independent of capture origin and transport provenance.
 */
export function mergeChat(existing: ChatMaterial | null | undefined, incoming: ChatMaterial): MergeResult<ChatMaterial> {
  const incomingId = requireEntityId(incoming, 'chat_id', 'Chat');
  if (existing === null || existing === undefined) {
    return { action: 'insert', value: clone(incoming.tombstone === true ? { chat_id: incomingId, tombstone: true } : incoming) };
  }
  const existingId = requireEntityId(existing, 'chat_id', 'Stored chat');
  if (incomingId !== existingId) {
    throw new InvariantViolation('identity_conflict', 'Chat IDs do not match');
  }
  if (existing.tombstone === true) {
    if (incoming.tombstone === true) return { action: 'noop', value: clone(existing) };
    throw new InvariantViolation('tombstone_revive', `Chat ${incomingId} cannot be resurrected`);
  }
  if (incoming.tombstone === true) {
    return { action: 'replace', value: { chat_id: incomingId, tombstone: true } };
  }

  const existingKind = existing.record_kind ?? 'full';
  const incomingKind = incoming.record_kind ?? 'full';
  if (!['placeholder', 'full'].includes(existingKind) || !['placeholder', 'full'].includes(incomingKind)) {
    throw new InvariantViolation('invalid_entity', 'Chat record_kind must be placeholder or full');
  }
  if (existing.platform_user_id !== null && incoming.platform_user_id !== null
    && existing.platform_user_id !== incoming.platform_user_id) {
    throw new InvariantViolation(
      'identity_conflict',
      `Chat ${incomingId} has conflicting platform identity`,
    );
  }
  if (existingKind === 'full' && incomingKind === 'placeholder') {
    return { action: 'noop', value: clone(existing) };
  }
  if (existingKind === 'placeholder' && incomingKind === 'full') {
    return { action: 'replace', value: clone(incoming) };
  }
  if (existing.record_kind === 'placeholder') {
    // A placeholder only fills in what is still unknown.
    const value = {
      ...existing,
      platform_user_id: existing.platform_user_id ?? incoming.platform_user_id,
      display_name: existing.display_name ?? incoming.display_name,
      updated_at: existing.updated_at ?? incoming.updated_at,
    };
    return { action: normalizedMaterialEqual(existing, value) ? 'noop' : 'replace', value: clone(value) };
  }

  const existingTime = Date.parse(existing.updated_at ?? '');
  const incomingTime = Date.parse(incoming.updated_at ?? '');
  if (!Number.isFinite(existingTime) || !Number.isFinite(incomingTime)) {
    throw new InvariantViolation('invalid_entity', `Chat ${incomingId} has an invalid updated_at`);
  }
  if (incomingTime < existingTime) return { action: 'noop', value: clone(existing) };
  if (incomingTime > existingTime) return { action: 'replace', value: clone(incoming) };
  if (normalizedMaterialEqual(existing, incoming)) {
    return { action: 'noop', value: clone(existing) };
  }
  throw new InvariantViolation(
    'material_conflict',
    `Chat ${incomingId} conflicts at the same upstream updated_at`,
  );
}

async function messageReceipt(message: RawMessage, tx: Comparison): Promise<MessageReceipt> {
  const { text, event_kind, observation: evidence, ...immutable } = message;
  const message_id = message.message_id;
  const chat_id = requireEntityId(message, 'chat_id', 'Message');
  const observation = evidence === undefined ? undefined : clone(evidence);
  if (typeof text !== 'string' || (observation !== undefined && !isMessageObservation(observation, message_id))) {
    throw new InvariantViolation('invalid_entity', 'Invalid message text or observation');
  }
  const [immutable_mac, wording_mac, event_kind_mac] = await Promise.all([
    tx.messageComparison(message_id, 'immutable', canonical(immutable)),
    tx.messageComparison(message_id, 'wording', text),
    event_kind == null ? null : tx.messageComparison(message_id, 'event_kind', canonical(event_kind)),
  ]);
  return {
    message_id, chat_id, immutable_mac, wording_mac, event_kind_mac,
    ...(observation === undefined ? {} : { observation }),
  };
}

/** Only the queued change needs the original wording and kind. */
export async function mergeMessage(
  existing: MessageMaterial | null | undefined, incoming: MessageInput, tx: Comparison, resetObservation = false,
): Promise<MergeResult<MessageMaterial>> {
  const incomingId = requireEntityId(incoming, 'message_id', 'Message');
  if (existing === null || existing === undefined) {
    return {
      action: 'insert',
      value: incoming.tombstone === true ? messageTombstone(incoming) : await messageReceipt(incoming, tx),
    };
  }
  const existingId = requireEntityId(existing, 'message_id', 'Stored message');
  if (incomingId !== existingId) {
    throw new InvariantViolation('identity_conflict', 'Message IDs do not match');
  }
  if (existing.tombstone === true) {
    if (incoming.tombstone === true) {
      const storedTombstone = messageTombstone(existing);
      const repeatedTombstone = messageTombstone(incoming, storedTombstone.chat_id);
      if (repeatedTombstone.chat_id !== storedTombstone.chat_id) {
        throw new InvariantViolation(
          'identity_conflict',
          `Message ${incomingId} tombstone has conflicting parent chat_id`,
        );
      }
      return { action: 'noop', value: clone(storedTombstone) };
    }
    throw new InvariantViolation('tombstone_revive', `Message ${incomingId} cannot be resurrected`);
  }
  if (incoming.tombstone === true) {
    const existingChatId = requireEntityId(existing, 'chat_id', 'Stored message');
    const nextTombstone = messageTombstone(incoming, existingChatId);
    if (nextTombstone.chat_id !== existingChatId) {
      throw new InvariantViolation(
        'identity_conflict',
        `Message ${incomingId} tombstone has conflicting parent chat_id`,
      );
    }
    return {
      action: 'replace',
      value: nextTombstone,
    };
  }
  const receipt = await messageReceipt(incoming, tx);
  if (existing.immutable_mac !== receipt.immutable_mac) {
    throw new InvariantViolation(
      'material_conflict',
      `Message ${incomingId} has conflicting immutable material`,
    );
  }
  // Evidence applies to one wording and may have been lost in a restore.
  if (resetObservation || existing.wording_mac !== receipt.wording_mac) return { action: 'replace', value: receipt };
  receipt.event_kind_mac ??= existing.event_kind_mac;
  const observation = mergeObservation(existing.observation, receipt.observation);
  if (receipt.event_kind_mac === existing.event_kind_mac && normalizedMaterialEqual(existing.observation, observation)) {
    return { action: 'noop', value: clone(existing) };
  }
  if (observation) receipt.observation = clone(observation);
  return { action: 'replace', value: receipt };
}

export function entityForChange(change: RawIngestChange): Entity {
  switch (change?.type) {
    case 'chat.upsert':
      return { kind: 'chat', id: change.chat.chat_id, value: change.chat };
    case 'chat.delete':
      return {
        kind: 'chat',
        id: change.chat_id,
        value: { chat_id: change.chat_id, tombstone: true },
      };
    case 'message.upsert':
      return { kind: 'message', id: change.message.message_id, value: change.message };
    case 'message.delete':
      return {
        kind: 'message',
        id: change.message_id,
        value: {
          message_id: change.message_id,
          chat_id: change.chat_id,
          tombstone: true,
        },
      };
    case 'coverage.observed':
      return { kind: 'coverage_evidence', id: null, value: change.evidence };
    default:
      throw invalidChange(change);
  }
}

function invalidChange(change: { type?: unknown }) {
  return new InvariantViolation('invalid_change', `Unsupported change ${String(change?.type)}`);
}
