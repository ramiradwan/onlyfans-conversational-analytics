import type { RawIngestChange } from '../protocol/read-only-validation.mts';
import type { IngestionMeta, IngestionTransaction, OutboxItem, StoredOutboxItem } from './ingestion-types.mts';

export const PENDING_MESSAGE_LIFETIME_MS = 7 * 24 * 60 * 60 * 1000;

type Upsert = Extract<RawIngestChange, { type: 'message.upsert' }>;
type Removal = Extract<RawIngestChange, { type: 'message.delete' | 'chat.delete' }>;

export function pendingDeadline(entry: StoredOutboxItem) {
  const deadline = entry.expires_at;
  if (!Number.isSafeInteger(deadline) || deadline === undefined || deadline <= 0) {
    throw new Error('Invalid pending message deadline');
  }
  return deadline;
}

// Only this store holds text. The authenticated reference survives an offline
// sweep so a missing body can be distinguished from an expired delivery.
export async function savePendingMessage(
  tx: IngestionTransaction, meta: IngestionMeta, item: Omit<OutboxItem, 'change'>, change: Upsert, deadline: number,
) {
  const { message_id, chat_id } = change.message;
  const { source_seq } = item;
  await tx.put('pending_bodies', { source_seq, message_id, chat_id, expires_at: deadline, change });
  await tx.put('outbox', { ...item, expires_at: deadline, change: { type: 'message.pending', message_id, chat_id } });
  meta.pending_message_count++;
  meta.pending_expires_at = Math.min(meta.pending_expires_at ?? deadline, deadline);
}

export async function readPendingDelivery(
  tx: IngestionTransaction, entry: StoredOutboxItem, now: () => number,
): Promise<OutboxItem | null> {
  const { change } = entry;
  if (change.type !== 'message.pending') return { ...entry, change };
  const deadline = pendingDeadline(entry);
  if (now() >= deadline) return null;
  const body = await tx.get('pending_bodies', entry.source_seq);
  if (now() >= deadline) return null;
  // Only accept a missing body if a successful offline sweep recorded the
  // precise deadline in its authenticated delivery header.
  if (!body && await tx.wasSwept(entry.source_seq, deadline)) return null;
  if (!body || body.expires_at !== deadline || body.source_seq !== entry.source_seq
    || body.change.type !== 'message.upsert' || body.message_id !== change.message_id || body.chat_id !== change.chat_id
    || body.change.message.message_id !== change.message_id || body.change.message.chat_id !== change.chat_id) {
    throw new Error('Missing or inconsistent pending message');
  }
  return { ...entry, change: body.change };
}

export async function removePendingBody(tx: IngestionTransaction, meta: IngestionMeta, entry: StoredOutboxItem) {
  await tx.delete('pending_bodies', entry.source_seq);
  if (--meta.pending_message_count < 0) throw new Error('Invalid pending message count');
  if (meta.pending_expires_at === entry.expires_at) meta.pending_expires_at = null;
}

export async function refreshPendingDeadline(tx: IngestionTransaction, meta: IngestionMeta) {
  if (meta.pending_message_count === 0) meta.pending_expires_at = null;
  else if (meta.pending_expires_at === null) {
    const [next] = await tx.getPageFromIndex('pending_bodies', 'expires_at', { limit: 1 });
    meta.pending_expires_at = next?.value.expires_at ?? null;
  }
}

// A deletion supersedes every queued wording of the same message. Retain
// delivery identities and ordering, including when a confirmation was lost.
export async function removePendingMessages(tx: IngestionTransaction, meta: IngestionMeta, removal: Removal) {
  meta.deletion_revision++;
  const byMessage = removal.type === 'message.delete';
  const field = byMessage ? 'message_id' : 'chat_id';
  const key = byMessage ? removal.message_id : removal.chat_id;
  while (meta.pending_message_count) {
    const page = await tx.getAllKeysFromIndex('pending_bodies', field, key, 100);
    for (const source_seq of page) {
      const entry = await tx.get('outbox', source_seq);
      if (!entry || entry.change.type !== 'message.pending' || entry.change[field] !== key
        || entry.change.chat_id !== removal.chat_id) throw new Error('Inconsistent pending deletion');
      const { chat_id, message_id } = entry.change;
      await tx.put('outbox', {
        event_id: entry.event_id, source_seq, acquisition_origin: entry.acquisition_origin,
        change: { type: 'message.delete', message_id, chat_id },
      });
      await removePendingBody(tx, meta, entry);
    }
    if (page.length < 100) break;
  }
  await refreshPendingDeadline(tx, meta);
}
