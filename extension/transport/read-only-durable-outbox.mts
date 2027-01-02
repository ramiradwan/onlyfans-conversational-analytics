import {
  InvariantViolation,
  entityForChange,
  mergeChat,
  mergeMessage,
} from './entity-merge.mts';
import { resetForRecovery } from './acquisition-allowance.mts';
import { inventoryChatMaterial } from './inventory-chat-normalization.mts';
import {
  PENDING_MESSAGE_LIFETIME_MS, pendingDeadline, readPendingDelivery, refreshPendingDeadline,
  removePendingBody, removePendingMessages, savePendingMessage,
} from './pending-message-delivery.mts';
import { assertDeliveryFresh, DELIVERY_RECEIPT_SCHEMA, DELIVERY_RECEIPT_RETENTION_MS } from './delivery-acceptance-core.mts';
import type { CoverageEvidence, RawChat, RawIngestChange } from '../protocol/read-only-validation.mts';
import type { AgentConfigDocumentResponse } from '../protocol/types.mts';
import type { CatchupControl, HistoryJob, InventoryJob } from './acquisition-types.mts';
import type {
  ChatMaterial, CommitPageOptions, DeliveryInput, DeliveryResult, EntityEnvelope, IngestionMeta,
  IngestionStorage, IngestionTransaction, Material, MessageMaterial, Origin, OutboxItem, SnapshotChunk, SnapshotManifest,
  SnapshotProgress, SnapshotRecord, StoredOutboxItem, TransactionGuard, ValidateAuthorization,
} from './ingestion-types.mts';

const clone = <T,>(value: T) => structuredClone(value);

export const INGESTION_STATE_VERSION = 3;
export const INGESTION_META_KEY = 'state';
export const APPLIED_CONFIG_KEY = 'active';
export const SNAPSHOT_MAX_FRAME_BYTES = 524_288;
export const SNAPSHOT_TARGET_BYTES = 458_752;
export const SNAPSHOT_MAX_RECORD_BYTES = 393_216;
export const SNAPSHOT_MAX_RECORDS = 100;
export const COVERAGE_SOURCE_SEQUENCE_INDEX = 'last_source_seq';
const REPLACED_ROWS_PER_PAGE = 100;

export const INGESTION_STORES = Object.freeze({
  meta: 'meta',
  outbox: 'outbox',
  pendingBodies: 'pending_bodies',
  chats: 'chats',
  messages: 'messages',
  coverageEvidence: 'coverage_evidence',
  historyJobs: 'history_jobs',
  config: 'config',
  deliveryReceipts: 'delivery_receipts',
  snapshotManifests: 'snapshot_manifests',
  snapshotChunks: 'snapshot_chunks',
  confirmedChats: 'confirmed_chats',
  recoveryGaps: 'recovery_gaps',
  credentials: 'credentials',
});

const SNAPSHOT_KINDS = Object.freeze(['chat', 'message'] as const);
const STORE_FOR_KIND = Object.freeze({
  chat: INGESTION_STORES.chats,
  message: INGESTION_STORES.messages,
  coverage_evidence: INGESTION_STORES.coverageEvidence,
});

function encodedBytes(value: unknown) {
  return new TextEncoder().encode(JSON.stringify(value)).byteLength;
}

// The connection supplies the rest of the frame. Compare the variable fields
// so that a shorter observation can still recover an oversized history item.
function deliveryBytes(change: RawIngestChange, acquisition_origin: Origin, source_seq: number, checkId?: string | null) {
  return encodedBytes({ change, acquisition_origin, source_seq, ...(checkId ? { check_id: checkId } : {}) });
}

function isObject(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object';
}

function stable(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(stable);
  if (isObject(value)) {
    return Object.fromEntries(Object.keys(value).sort().map((key) => [key, stable(value[key])]));
  }
  return value;
}

function exactlyEqual(left: unknown, right: unknown) {
  return JSON.stringify(stable(left)) === JSON.stringify(stable(right));
}

function assertNonEmptyString(value: unknown, label: string) {
  if (typeof value !== 'string' || value.length === 0) throw new Error(`${label} is required`);
  return value;
}

function emptyMeta(creatorAccountId: string, agentStreamId: string): IngestionMeta {
  return {
    version: INGESTION_STATE_VERSION,
    creator_account_id: creatorAccountId,
    agent_stream_id: agentStreamId,
    account_epoch: 1,
    last_source_seq: 0,
    acknowledged_source_seq: 0,
    recovery_floor_seq: 0,
    applied_config_revision: null,
    outbox_count: 0,
    pending_message_count: 0,
    pending_expires_at: null,
    missing_message_count: 0,
    discard_coverage_through_seq: 0,
    deletion_revision: 0,
    entity_counts: { chats: 0, messages: 0, coverage_evidence: 0 },
    pending_snapshot: null,
  };
}

function validateMeta(meta: IngestionMeta, creatorAccountId: string) {
  if (
    meta?.version !== INGESTION_STATE_VERSION
    || meta.creator_account_id !== creatorAccountId
    || typeof meta.agent_stream_id !== 'string'
    || !Number.isSafeInteger(meta.account_epoch)
    || meta.account_epoch < 1
    || !Number.isSafeInteger(meta.last_source_seq)
    || meta.last_source_seq < 0
    || !Number.isSafeInteger(meta.acknowledged_source_seq)
    || meta.acknowledged_source_seq < 0
    || meta.acknowledged_source_seq > meta.last_source_seq
    || !Number.isSafeInteger(meta.recovery_floor_seq)
    || meta.recovery_floor_seq < 0
    || meta.recovery_floor_seq > meta.acknowledged_source_seq
    || !Number.isSafeInteger(meta.outbox_count)
    || meta.outbox_count < 0
    || !Number.isSafeInteger(meta.pending_message_count) || meta.pending_message_count < 0
    || meta.pending_message_count > meta.outbox_count
    || meta.pending_expires_at !== null && (!Number.isSafeInteger(meta.pending_expires_at) || meta.pending_expires_at <= 0)
    || !Number.isSafeInteger(meta.missing_message_count) || meta.missing_message_count < 0
    || !Number.isSafeInteger(meta.discard_coverage_through_seq) || meta.discard_coverage_through_seq < 0
    || meta.discard_coverage_through_seq > meta.last_source_seq
    || !Number.isSafeInteger(meta.deletion_revision) || meta.deletion_revision < 0
  ) {
    throw new Error('Stored account-partitioned Agent state is invalid');
  }
  return clone(meta);
}

function materialFromEnvelope<T extends Material>(envelope: EntityEnvelope<T> | undefined | null): T | null {
  if (envelope === undefined || envelope === null) return null;
  const material: T & { last_source_seq?: number; last_origin?: Origin } = clone(envelope);
  delete material.last_source_seq;
  delete material.last_origin;
  return material;
}

function evidenceKey(evidence: CoverageEvidence) {
  const generation = assertNonEmptyString(evidence?.generation_id, 'Coverage generation_id');
  switch (evidence.type) {
    // The job of a check commits each piece of its evidence once, so no later one is compared with it.
    case 'check.chat_reconciled':
    case 'check.inventory_closed':
    case 'check.completed':
    case 'check.abandoned': return null;
    case 'generation.started': return `${generation}:00:started`;
    case 'inventory.member':
      return `${generation}:10:member:${assertNonEmptyString(evidence.conversation_id, 'conversation_id')}`;
    case 'inventory.ended': return `${generation}:20:inventory-ended`;
    case 'conversation.history_started':
      return `${generation}:30:history:${assertNonEmptyString(evidence.conversation_id, 'conversation_id')}`;
    case 'conversation.head_reconciled':
      return `${generation}:40:head:${assertNonEmptyString(evidence.conversation_id, 'conversation_id')}`;
    case 'generation.closed': return `${generation}:50:closed`;
    default: throw new InvariantViolation('invalid_evidence', 'Unknown coverage evidence type');
  }
}

function snapshotChunkKey(snapshotId: string, chunkIndex: number) {
  return `${snapshotId}:${String(chunkIndex).padStart(8, '0')}`;
}

function snapshotRecord(row: ChatMaterial | EntityEnvelope<MessageMaterial>, through: number): SnapshotRecord | null {
  if ('message_id' in row) {
    if (row.tombstone !== true || row.last_source_seq > through) return null;
    return { tombstone: true, message_id: row.message_id, chat_id: row.chat_id };
  }
  return row.tombstone === true ? { tombstone: true, chat_id: row.chat_id } : { tombstone: false, chat: row };
}

function requireRecoveryScan(meta: IngestionMeta) {
  const snapshot = meta.pending_snapshot;
  if (snapshot?.state === 'building' && snapshot.rollback_checkpoint !== undefined) {
    throw new InvariantViolation('recovery_in_progress', 'Waiting for the restored checkpoint scan');
  }
}

async function adjustMissingCount(tx: IngestionTransaction, meta: IngestionMeta, chatId: string, delta: number) {
  const gap = await tx.get(INGESTION_STORES.recoveryGaps, chatId);
  const count = (gap?.missing_count ?? 0) + delta;
  meta.missing_message_count += delta;
  if (!Number.isSafeInteger(count) || count < 0 || meta.missing_message_count < 0) throw new Error('Invalid missing message count');
  if (count === 0 && !gap?.refused_version) await tx.delete(INGESTION_STORES.recoveryGaps, chatId);
  else await tx.put(INGESTION_STORES.recoveryGaps, { ...gap, chat_id: chatId, missing_count: count });
}

async function applyCoverageEvidence(
  tx: IngestionTransaction, meta: IngestionMeta, value: CoverageEvidence, sourceSeq: number, origin: Origin,
) {
  const evidence = clone(value);
  const key = evidenceKey(evidence);
  if (key === null) return { action: 'insert' };
  const existing = await tx.get(INGESTION_STORES.coverageEvidence, key);
  if (existing !== undefined) {
    if (exactlyEqual(existing.evidence, evidence)) return { action: 'noop' };
    if (evidence.type !== 'conversation.head_reconciled') throw new InvariantViolation(
      'evidence_conflict',
      `Coverage evidence ${key} was reused with conflicting material`,
    );
  }
  await tx.put(INGESTION_STORES.coverageEvidence, {
    evidence_key: key,
    evidence,
    last_source_seq: sourceSeq,
    last_origin: origin,
  });
  if (existing === undefined) meta.entity_counts.coverage_evidence += 1;
  return { action: existing === undefined ? 'insert' : 'replace' };
}

async function applyEntityChange(
  tx: IngestionTransaction, meta: IngestionMeta, change: RawIngestChange, sourceSeq: number, origin: Origin, now: () => number,
  checkId: string | null,
): Promise<{ action: string; expires_at?: number }> {
  const entity = entityForChange(change);
  if (entity.kind === 'coverage_evidence') {
    return applyCoverageEvidence(tx, meta, entity.value, sourceSeq, origin);
  }
  const storeName = STORE_FOR_KIND[entity.kind];
  const existing = await tx.get(storeName, entity.id);
  const existingMaterial = materialFromEnvelope<ChatMaterial | MessageMaterial>(existing);
  let result;
  let expires_at;
  if (entity.kind === 'chat') {
    if (existingMaterial && 'message_id' in existingMaterial) throw new Error('Invalid stored chat');
    result = mergeChat(existingMaterial, entity.value);
    if (result.value.tombstone && result.action !== 'noop') {
      const gap = await tx.get(INGESTION_STORES.recoveryGaps, entity.id);
      if (gap) {
        meta.missing_message_count -= gap.missing_count;
        await tx.delete(INGESTION_STORES.recoveryGaps, entity.id);
      }
    }
  } else {
    if (existingMaterial && !('message_id' in existingMaterial)) throw new Error('Invalid stored message');
    const removed = meta.deletion_revision > 0 && (await tx.get(INGESTION_STORES.chats, entity.value.chat_id))?.tombstone;
    if (removed && !entity.value.tombstone) {
      throw new InvariantViolation('tombstone_revive', `Chat ${entity.value.chat_id} cannot be resurrected`);
    }
    // A pending enrichment can depend on evidence the app lost in a restore.
    // Track the first contributor to each wording, separate from the latest
    // delivery that can prove the message exists.
    const since = existingMaterial && !existingMaterial.tombstone
      ? existingMaterial.evidence_since_seq ?? existing?.last_source_seq : undefined;
    const missing = existingMaterial?.tombstone !== true && existingMaterial?.missing === true;
    const resetObservation = missing || (since !== undefined && since <= meta.recovery_floor_seq);
    result = await mergeMessage(existingMaterial, entity.value, tx, resetObservation);
    if (!result.value.tombstone && result.action !== 'noop') {
      if (existingMaterial && !existingMaterial.tombstone && existingMaterial.oversized_bytes
        && result.value.wording_mac === existingMaterial.wording_mac
        && deliveryBytes(change, origin, sourceSeq, checkId) >= existingMaterial.oversized_bytes) return { action: 'noop' };
      if (existing && existing.last_source_seq > meta.acknowledged_source_seq) {
        // A second observation or enrichment cannot give an undelivered
        // message another week. Wait for reconciliation before rereading it.
        const previous = await tx.get(INGESTION_STORES.outbox, existing.last_source_seq);
        if (previous?.change.type === 'delivery.gap') return { action: 'noop' };
        if (previous?.change.type !== 'message.pending') throw new Error('Missing pending message reference');
        expires_at = pendingDeadline(previous);
        if (expires_at <= now() || await tx.wasSwept(previous.source_seq, expires_at)) return { action: 'noop' };
      } else expires_at = now() + PENDING_MESSAGE_LIFETIME_MS;
    }
    if (missing && !removed) await adjustMissingCount(tx, meta, result.value.chat_id, -1);
    if (!resetObservation && since !== undefined && existingMaterial && !existingMaterial.tombstone
      && !result.value.tombstone && result.value.wording_mac === existingMaterial.wording_mac) {
      result.value.evidence_since_seq = since;
    }
  }
  if (result.action === 'noop') return result;
  await tx.put(storeName, {
    ...clone(result.value),
    last_source_seq: sourceSeq,
    last_origin: origin,
  });
  if (existing === undefined) meta.entity_counts[storeName] += 1;
  return expires_at === undefined ? result : { action: result.action, expires_at };
}

async function appendChange(
  tx: IngestionTransaction, meta: IngestionMeta, now: () => number, change: RawIngestChange,
  origin: Origin, eventId: string, checkId: string | null = null,
): Promise<OutboxItem | null> {
  const candidateSeq = meta.last_source_seq + 1;
  if (change.type === 'coverage.observed') {
    const evidence = change.evidence;
    // Neither reaching the oldest visible page nor losing access to a chat
    // proves that a missing message in the middle was recovered.
    if (evidence.type === 'conversation.history_started'
      || (evidence.type === 'conversation.head_reconciled' && evidence.unread_reason === 'gone')) {
      requireRecoveryScan(meta);
      const gap = await tx.get(INGESTION_STORES.recoveryGaps, evidence.conversation_id);
      if (gap?.missing_count) {
        if (evidence.type === 'conversation.history_started') return null;
        change = { ...change, evidence: { ...evidence, unread_reason: 'refused' } };
      }
    }
  }
  const merged = await applyEntityChange(tx, meta, change, candidateSeq, origin, now, checkId);
  if (merged.action === 'noop') return null;
  const item = {
    event_id: eventId,
    source_seq: candidateSeq,
    acquisition_origin: origin,
    ...(checkId === null ? {} : { check_id: checkId }),
  };
  if (change.type === 'message.upsert') {
    if (!merged.expires_at) throw new Error('Expected pending message deadline');
    await savePendingMessage(tx, meta, item, change, merged.expires_at);
  } else {
    if (change.type === 'message.delete' || change.type === 'chat.delete') await removePendingMessages(tx, meta, change);
    await tx.put(INGESTION_STORES.outbox, { ...item, change });
  }
  meta.last_source_seq = candidateSeq;
  meta.outbox_count += 1;
  return { ...item, change: clone(change) };
}

function cloneMetaForWrite(meta: IngestionMeta | undefined) {
  if (meta === undefined) throw new Error('Stored account-partitioned Agent state is missing');
  const result = clone(meta);
  result.entity_counts ??= { chats: 0, messages: 0, coverage_evidence: 0 };
  return result;
}

function last<T>(page: T[]): T {
  const value = page.at(-1);
  if (value === undefined) throw new Error('Missing ingestion page cursor');
  return value;
}

const JOB_IDENTITY_FIELDS = [
  'job_id', 'generation_id', 'kind', 'conversation_id', 'as_of', 'account_epoch',
  'creator_account_id', 'authorization_revision', 'authorized_platform_creator_id',
] as const;
type JobIdentity = Partial<Record<typeof JOB_IDENTITY_FIELDS[number], string | number>>;

function sameHistoryJob(left: JobIdentity, right: JobIdentity) {
  return JOB_IDENTITY_FIELDS.every(field => left[field] === right[field]);
}

// A terminal page proves a boundary, not the presence of the named head.
// The same transaction sees prior pages, the current page and known removals.
// A stored head does not explain a read that found no messages at all.
async function requireHead(tx: IngestionTransaction, meta: IngestionMeta, chatId: string, messageId: string, empty: boolean) {
  const message = await tx.get(INGESTION_STORES.messages, messageId);
  if (message?.chat_id !== chatId || (!message.tombstone && (empty || message.missing || message.last_source_seq <= meta.recovery_floor_seq))) {
    throw new InvariantViolation('missing_head', 'Listed message is missing');
  }
}

async function clearSnapshot(tx: IngestionTransaction, meta: IngestionMeta) {
  if (!meta.pending_snapshot) return;
  await tx.clear(INGESTION_STORES.snapshotChunks);
  await tx.clear(INGESTION_STORES.snapshotManifests);
  meta.pending_snapshot = null;
}

async function startSnapshot(
  tx: IngestionTransaction, meta: IngestionMeta, snapshotId: string,
  through = meta.acknowledged_source_seq, recovering = false, rollbackCheckpoint?: number,
) {
  const snapshot = {
    snapshot_id: snapshotId,
    through_seq: through,
    ...(recovering ? { discard_coverage_through_seq: meta.last_source_seq } : {}),
    ...(rollbackCheckpoint !== undefined ? { rollback_checkpoint: rollbackCheckpoint } : {}),
    state: 'building' as const,
  };
  meta.pending_snapshot = { ...snapshot, next_expected_chunk_index: 0 };
  const manifest: SnapshotManifest = {
    ...snapshot,
    scan_kind_index: 0,
    scan_after_key: null,
    next_chunk_index: 0,
    chunk_count: null,
    record_counts: { chats: 0, messages: 0, coverage_evidence: 0 },
  };
  await tx.put(INGESTION_STORES.snapshotManifests, manifest);
  return manifest;
}

function validateCheckpoint(meta: IngestionMeta, committed: number) {
  if (!Number.isSafeInteger(committed) || committed < 0 || committed > meta.last_source_seq) {
    throw new Error('Acknowledgment exceeds the locally recorded source sequence');
  }
}

// Advance the confirmed chat view and remove exactly the committed prefix in
// one transaction. Each queued replacement remains independent until then.
async function advanceCheckpoint(tx: IngestionTransaction, meta: IngestionMeta, committed: number) {
  while (meta.acknowledged_source_seq < committed) {
    const page = await tx.getPage(INGESTION_STORES.outbox, {
      afterKey: meta.acknowledged_source_seq, limit: Math.min(100, committed - meta.acknowledged_source_seq),
    });
    if (!page.length) throw new Error('Missing committed delivery');
    for (const { key, value } of page) {
      if (key !== meta.acknowledged_source_seq + 1 || value.source_seq !== key) {
        throw new Error('Noncontiguous committed delivery');
      }
      if (value.change.type === 'chat.upsert' || value.change.type === 'chat.delete') {
        const entity = entityForChange(value.change);
        if (entity.kind === 'chat') await tx.put(INGESTION_STORES.confirmedChats, entity.value);
      }
      if (value.change.type === 'message.pending') await removePendingBody(tx, meta, value);
      await tx.delete(INGESTION_STORES.outbox, key);
      meta.acknowledged_source_seq = key;
      meta.outbox_count--;
    }
  }
  await refreshPendingDeadline(tx, meta);
}

async function acquisitionControl(tx: IngestionTransaction, meta: IngestionMeta): Promise<CatchupControl> {
  const state = await tx.get(INGESTION_STORES.historyJobs, 'catchup:control')
    ?? { job_id: 'catchup:control', kind: 'catchup_control', schema_version: 1, account_epoch: meta.account_epoch };
  if (state.kind !== 'catchup_control') throw new Error('Invalid acquisition control row');
  state.account_epoch = meta.account_epoch;
  return state;
}

function retryDeadline(job: HistoryJob) {
  if (job.kind === 'catchup_control') return 0;
  const wait = job.parameter_wait?.next_attempt_at ?? 0;
  if (job.kind === 'signing_dependency') return wait;
  if (job.kind === 'catchup') {
    return job.phase === 'completed' || job.phase === 'abandoned' ? 0 : Math.max(wait, job.retry_at ?? 0);
  }
  if (job.phase === 'complete') return 0;
  // A closed inventory may still be waiting to retry discovery or a lookup.
  return Math.max(wait, Date.parse(job.next_attempt_at ?? '') || 0);
}

// The version that refused a chat is kept for the chat, so it applies to every reading.
async function setRefusedVersion(tx: IngestionTransaction, chat_id: string, refused_version: string | null) {
  const gap = await tx.get(INGESTION_STORES.recoveryGaps, chat_id);
  const missing_count = gap?.missing_count ?? 0;
  if (refused_version) await tx.put(INGESTION_STORES.recoveryGaps, { chat_id, missing_count, refused_version });
  else if (missing_count) await tx.put(INGESTION_STORES.recoveryGaps, { chat_id, missing_count });
  else if (gap) await tx.delete(INGESTION_STORES.recoveryGaps, chat_id);
}

async function resetHistory(tx: IngestionTransaction, meta: IngestionMeta) {
  const state = await acquisitionControl(tx, meta);
  let afterKey: string | null = null;
  let deadline = state.recovery_not_before ?? 0;
  while (true) {
    const page: { key: string; value: HistoryJob }[] = await tx.getPage(
      INGESTION_STORES.historyJobs, { afterKey, limit: 100 },
    );
    for (const { value } of page) {
      if (value.account_epoch !== meta.account_epoch) continue;
      deadline = Math.max(deadline, retryDeadline(value));
    }
    if (page.length < 100) break;
    afterKey = last(page).key;
  }
  if (deadline > 0) state.recovery_not_before = deadline;
  meta.account_epoch++;
  state.account_epoch = meta.account_epoch;
  resetForRecovery(state);
  await tx.clear(INGESTION_STORES.historyJobs);
  await tx.put(INGESTION_STORES.historyJobs, state);
  await tx.clear(INGESTION_STORES.coverageEvidence);
  meta.entity_counts.coverage_evidence = 0;
}

export interface OutboxOptions {
  storage: IngestionStorage;
  creatorAccountId: string;
  idFactory?: () => string;
  now?: () => number;
}

/** Pending deliveries, comparison records and confirmed baselines for one account. */
export class DurableIngestOutbox {
  readonly creatorAccountId: string;
  readonly storage: IngestionStorage;
  readonly idFactory: () => string;
  readonly now: () => number;
  meta: IngestionMeta | null = null;
  private initializing: Promise<ReturnType<DurableIngestOutbox['identityState']>> | null = null;
  private writeChain = Promise.resolve();
  protected invalidated = false;

  constructor({
    storage,
    creatorAccountId,
    idFactory = () => crypto.randomUUID(),
    now = Date.now,
  }: OutboxOptions) {
    if (typeof storage?.runTransaction !== 'function') {
      throw new Error('A transactional durable ingestion storage adapter is required');
    }
    this.creatorAccountId = assertNonEmptyString(creatorAccountId, 'creatorAccountId');
    this.storage = storage;
    this.idFactory = idFactory;
    this.now = now;
  }

  get deletionRevision() { return this.meta?.deletion_revision ?? 0; }

  async initialize() {
    if (this.meta !== null) return this.identityState();
    if (this.initializing === null) {
      this.initializing = this.storage.runTransaction(
        'readwrite',
        [INGESTION_STORES.meta],
        async (tx) => {
          let meta = await tx.get(INGESTION_STORES.meta, INGESTION_META_KEY);
          if (meta === undefined) {
            meta = emptyMeta(this.creatorAccountId, this.idFactory());
            await tx.put(INGESTION_STORES.meta, meta, INGESTION_META_KEY);
          }
          return validateMeta(meta, this.creatorAccountId);
        },
      ).then((meta) => {
        this.meta = meta;
        return this.identityState();
      }).finally(() => { this.initializing = null; });
    }
    return this.initializing;
  }

  identityState() {
    if (this.meta === null) throw new Error('Durable outbox is not initialized');
    return {
      creator_account_id: this.meta.creator_account_id,
      agent_stream_id: this.meta.agent_stream_id,
      account_epoch: this.meta.account_epoch,
      last_source_seq: this.meta.last_source_seq,
      acknowledged_source_seq: this.meta.acknowledged_source_seq,
      applied_config_revision: this.meta.applied_config_revision,
      outbox_count: this.meta.outbox_count,
      entity_counts: clone(this.meta.entity_counts),
      pending_snapshot: clone(this.meta.pending_snapshot),
    };
  }

  snapshotState() {
    return this.identityState();
  }

  async entriesPage(afterSourceSeq: number | null = null, limit = SNAPSHOT_MAX_RECORDS) {
    await this.initialize();
    const page = await this.storage.runTransaction(
      'readonly',
      [INGESTION_STORES.outbox, INGESTION_STORES.pendingBodies],
      async tx => {
        const rows = await tx.getPage(INGESTION_STORES.outbox, { afterKey: afterSourceSeq, limit });
        return Promise.all(rows.map(async ({ value }) => ({
          value, delivery: await readPendingDelivery(tx, value, this.now),
        })));
      },
    );
    const deliveries: OutboxItem[] = [];
    for (const { value, delivery } of page) {
      const current = delivery ?? await this.replaceWithGap(value, 'expired');
      if (current) deliveries.push(current);
    }
    return deliveries;
  }

  /** Replace only the outstanding sequence. Its confirmation might have won the race. */
  async replaceWithGap(
    item: OutboxItem | StoredOutboxItem, reason: 'expired' | 'too_large',
  ): Promise<OutboxItem | null> {
    return this.queueMutation(async () => {
      const result = await this.storage.runTransaction('readwrite', [
        INGESTION_STORES.meta, INGESTION_STORES.outbox, INGESTION_STORES.pendingBodies,
        INGESTION_STORES.messages, INGESTION_STORES.chats, INGESTION_STORES.historyJobs,
        INGESTION_STORES.coverageEvidence, INGESTION_STORES.recoveryGaps,
      ], async tx => {
        const meta = cloneMetaForWrite(await tx.get(INGESTION_STORES.meta, INGESTION_META_KEY));
        if (item.source_seq <= meta.acknowledged_source_seq) return { meta, delivery: null };
        const entry = await tx.get(INGESTION_STORES.outbox, item.source_seq);
        if (!entry || entry.event_id !== item.event_id) throw new Error('Pending delivery identity changed');
        if (entry.change.type !== 'message.pending') return { meta, delivery: { ...entry, change: entry.change } };
        const deadline = pendingDeadline(entry);
        if (reason === 'expired' && this.now() < deadline && !await tx.wasSwept(entry.source_seq, deadline)) {
          throw new Error('Pending message has not expired');
        }
        const receipt = await tx.get(INGESTION_STORES.messages, entry.change.message_id);
        if (!receipt || receipt.chat_id !== entry.change.chat_id) throw new Error('Missing message receipt');
        const removed = receipt.tombstone || (meta.deletion_revision > 0 && (await tx.get(INGESTION_STORES.chats, receipt.chat_id))?.tombstone);
        if (!receipt.tombstone && !removed && receipt.last_source_seq === entry.source_seq && !receipt.missing) {
          if (reason === 'too_large' && item.change.type !== 'message.upsert') throw new Error('Missing oversized delivery');
          await tx.put(INGESTION_STORES.messages, {
            ...receipt, missing: true,
            ...(reason === 'too_large' && item.change.type === 'message.upsert'
              ? { oversized_bytes: deliveryBytes(item.change, item.acquisition_origin, item.source_seq, item.check_id) } : {}),
          });
          await adjustMissingCount(tx, meta, receipt.chat_id, 1);
        }
        // All observations and proof already queued belong to the old reading.
        // A run of expired entries can share one fence and one history reset.
        if (!removed && meta.discard_coverage_through_seq < meta.last_source_seq) {
          await resetHistory(tx, meta);
          meta.discard_coverage_through_seq = meta.last_source_seq;
        }
        const delivery = {
          event_id: entry.event_id, source_seq: entry.source_seq, acquisition_origin: entry.acquisition_origin,
          change: removed
            ? { type: 'message.delete' as const, chat_id: receipt.chat_id, message_id: receipt.message_id }
            : { type: 'delivery.gap' as const, reason, discard_coverage_through_seq: meta.discard_coverage_through_seq },
        };
        await tx.put(INGESTION_STORES.outbox, delivery);
        await removePendingBody(tx, meta, entry);
        await refreshPendingDeadline(tx, meta);
        if (this.invalidated) throw new Error('Account partition was invalidated');
        await tx.put(INGESTION_STORES.meta, meta, INGESTION_META_KEY);
        return { meta, delivery };
      });
      this.meta = result.meta;
      return result.delivery;
    });
  }

  /** Compatibility/testing helper; production transport uses entriesPage. */
  async entries() {
    const values = [];
    let after: number | null = null;
    while (true) {
      const page = await this.entriesPage(after, SNAPSHOT_MAX_RECORDS);
      for (const item of page) {
        delete item.expires_at;
        values.push(item);
      }
      if (page.length < SNAPSHOT_MAX_RECORDS) return values;
      after = last(page).source_seq;
    }
  }

  async enqueueDelivery(
    { delivery, change, parentChange = null, payloadDigest, now = Date.now }: DeliveryInput,
    guard: TransactionGuard = {},
  ) {
    const assertCurrent = () => {
      guard.signal?.throwIfAborted();
      guard.assertCurrent?.();
      if (this.invalidated) throw new Error('Account partition was invalidated');
      assertDeliveryFresh(delivery, now());
    };
    assertCurrent();
    if (parentChange !== null && (change?.type !== 'message.upsert'
      || parentChange?.type !== 'chat.upsert'
      || change.message.chat_id !== parentChange.chat.chat_id)) {
      throw new Error('Message and placeholder parent must use the same chat_id');
    }
    return this.queueMutation(async () => {
      assertCurrent();
      const committed = await this.storage.runTransaction('readwrite', [
        INGESTION_STORES.meta, INGESTION_STORES.outbox, INGESTION_STORES.pendingBodies, INGESTION_STORES.chats,
        INGESTION_STORES.messages, INGESTION_STORES.recoveryGaps, INGESTION_STORES.historyJobs, INGESTION_STORES.coverageEvidence,
        INGESTION_STORES.deliveryReceipts,
      ], async (tx) => {
        assertCurrent();
        const meta = cloneMetaForWrite(await tx.get(INGESTION_STORES.meta, INGESTION_META_KEY));
        const existing = await tx.get(INGESTION_STORES.deliveryReceipts, delivery.delivery_id);
        if (existing !== undefined) {
          if (existing.schema !== DELIVERY_RECEIPT_SCHEMA || existing.payload_digest !== payloadDigest) {
            throw Object.assign(new Error('delivery_id_conflict'), { code: 'delivery_id_conflict', retryable: false });
          }
          assertCurrent();
          return { meta, result: existing.result };
        }
        const parent = parentChange === null ? null
          : await appendChange(tx, meta, this.now, parentChange, 'passive', this.idFactory());
        const item = await appendChange(tx, meta, this.now, change, 'passive', delivery.delivery_id);
        const result: DeliveryResult = {
          ok: true, delivery_id: delivery.delivery_id, accepted: true,
          source_seq: item?.source_seq ?? null, material_transition: parent !== null || item !== null,
        };
        await tx.put(INGESTION_STORES.deliveryReceipts, {
          delivery_id: delivery.delivery_id, schema: DELIVERY_RECEIPT_SCHEMA,
          payload_digest: payloadDigest, expires_at: delivery.created_at_ms + DELIVERY_RECEIPT_RETENTION_MS,
          result,
        });
        if (parent !== null || item !== null) await tx.put(INGESTION_STORES.meta, meta, INGESTION_META_KEY);
        const page = await tx.getPageFromIndex(INGESTION_STORES.deliveryReceipts, 'expires_at', { limit: 100 });
        for (const row of page) {
          if (row.value.expires_at > now()) break;
          await tx.delete(INGESTION_STORES.deliveryReceipts, row.key);
        }
        assertCurrent();
        return { meta, result };
      }, { ...guard, assertCurrent });
      this.meta = clone(committed.meta);
      return clone(committed.result);
    });
  }

  async enqueue(change: RawIngestChange, eventId = this.idFactory(), origin: Origin = 'passive') {
    return this.queueMutation(async () => {
      const item = await this.storage.runTransaction(
        'readwrite',
        [
          INGESTION_STORES.meta,
          INGESTION_STORES.outbox,
          INGESTION_STORES.pendingBodies,
          INGESTION_STORES.chats,
          INGESTION_STORES.messages, INGESTION_STORES.recoveryGaps, INGESTION_STORES.historyJobs,
          INGESTION_STORES.coverageEvidence,
        ],
        async (tx) => {
          const meta = cloneMetaForWrite(await tx.get(INGESTION_STORES.meta, INGESTION_META_KEY));
          const appended = await appendChange(tx, meta, this.now, change, origin, eventId);
          if (this.invalidated) throw new Error('Account partition was invalidated');
          if (appended !== null) await tx.put(INGESTION_STORES.meta, meta, INGESTION_META_KEY);
          return { appended, meta };
        },
      );
      this.meta = clone(item.meta);
      return clone(item.appended);
    });
  }

  async enqueueMessageWithParent(
    messageChange: RawIngestChange, parentChange: RawIngestChange, origin: Origin = 'passive',
  ) {
    if (messageChange?.type !== 'message.upsert' || parentChange?.type !== 'chat.upsert') {
      throw new Error('Dependency-closed capture requires chat.upsert then message.upsert');
    }
    if (messageChange.message?.chat_id !== parentChange.chat?.chat_id) {
      throw new Error('Message and placeholder parent must use the same chat_id');
    }
    return this.queueMutation(async () => {
      const committed = await this.storage.runTransaction(
        'readwrite',
        [
          INGESTION_STORES.meta,
          INGESTION_STORES.outbox,
          INGESTION_STORES.pendingBodies,
          INGESTION_STORES.chats,
          INGESTION_STORES.messages, INGESTION_STORES.recoveryGaps, INGESTION_STORES.historyJobs,
          INGESTION_STORES.coverageEvidence,
        ],
        async (tx) => {
          const meta = cloneMetaForWrite(await tx.get(INGESTION_STORES.meta, INGESTION_META_KEY));
          const parent = await appendChange(tx, meta, this.now, parentChange, origin, this.idFactory());
          const message = await appendChange(tx, meta, this.now, messageChange, origin, this.idFactory());
          if (this.invalidated) throw new Error('Account partition was invalidated');
          if (parent !== null || message !== null) {
            await tx.put(INGESTION_STORES.meta, meta, INGESTION_META_KEY);
          }
          return { parent, message, meta };
        },
      );
      this.meta = clone(committed.meta);
      return {
        items: [committed.parent, committed.message].filter(item => item !== null).map(clone),
        messageItem: clone(committed.message),
        parentCreated: committed.parent !== null,
      };
    });
  }

  async updateAcquisitionState(work: (state: CatchupControl) => unknown) {
    return this.queueMutation(() => this.storage.runTransaction('readwrite',
      [INGESTION_STORES.meta, INGESTION_STORES.historyJobs], async tx => {
        const meta = await tx.get(INGESTION_STORES.meta, INGESTION_META_KEY);
        if (!meta) throw new Error('Stored account-partitioned Agent state is missing');
        const state = await acquisitionControl(tx, meta);
        if (this.invalidated) throw new Error('Account epoch changed');
        await work(state);
        await tx.put(INGESTION_STORES.historyJobs, state);
        return clone(state);
      }));
  }

  async saveHistoryJob<Job extends HistoryJob>(
    job: Job, validateAuthorization: ValidateAuthorization | null = null, guard: TransactionGuard = {},
  ) {
    assertNonEmptyString(job?.job_id, 'history job_id');
    return this.queueMutation(async () => this.storage.runTransaction(
      'readwrite',
      [INGESTION_STORES.meta, INGESTION_STORES.historyJobs],
      async (tx) => {
        if (validateAuthorization !== null) await validateAuthorization();
        const meta = await tx.get(INGESTION_STORES.meta, INGESTION_META_KEY);
        if (!meta) throw new Error('Stored account-partitioned Agent state is missing');
        if (job.account_epoch !== meta.account_epoch) throw new Error('History job account epoch is stale');
        if (validateAuthorization !== null) await validateAuthorization();
        const next = clone(job);
        await tx.put(INGESTION_STORES.historyJobs, next);
        if (this.invalidated) throw new Error('Account partition was invalidated');
        return clone(next);
      },
      guard,
    ));
  }

  async historyJobs(limit = 1_000) {
    await this.initialize();
    return this.storage.runTransaction(
      'readonly',
      [INGESTION_STORES.historyJobs],
      async (tx) => (await tx.getPage(
        INGESTION_STORES.historyJobs,
        { afterKey: null, limit },
      )).map(({ value }) => clone(value)),
    );
  }

  async historyJobsPage(afterJobId: string | null = null, limit = 500) {
    await this.initialize();
    if (afterJobId !== null && (typeof afterJobId !== 'string' || afterJobId.length === 0)) {
      throw new Error('History job page cursor must be a non-empty job_id or null');
    }
    if (!Number.isSafeInteger(limit) || limit < 1 || limit > 1_000) {
      throw new Error('History job page limit must be between 1 and 1000');
    }
    return this.storage.runTransaction(
      'readonly',
      [INGESTION_STORES.historyJobs],
      async (tx) => (await tx.getPage(
        INGESTION_STORES.historyJobs,
        { afterKey: afterJobId, limit },
      )).map(({ value }) => clone(value)),
    );
  }

  async historyJob(jobId: string) {
    await this.initialize();
    assertNonEmptyString(jobId, 'history job_id');
    return this.storage.runTransaction(
      'readonly',
      [INGESTION_STORES.historyJobs],
      async (tx) => clone(await tx.get(INGESTION_STORES.historyJobs, jobId) ?? null),
    );
  }

  async historyConversationJobsPage(
    generationId: string,
    { afterJobId = null, limit = 500 }: { afterJobId?: string | null; limit?: number } = {},
  ) {
    await this.initialize();
    const generation = assertNonEmptyString(generationId, 'history generation_id');
    const prefix = `${generation}:conversation:`;
    if (
      afterJobId !== null
      && (typeof afterJobId !== 'string' || !afterJobId.startsWith(prefix))
    ) {
      throw new Error('Conversation job page cursor belongs to another generation');
    }
    if (!Number.isSafeInteger(limit) || limit < 1 || limit > 1_000) {
      throw new Error('Conversation job page limit must be between 1 and 1000');
    }
    return this.storage.runTransaction(
      'readonly',
      [INGESTION_STORES.historyJobs],
      async (tx) => {
        const rows = await tx.getPage(INGESTION_STORES.historyJobs, {
          afterKey: afterJobId ?? prefix,
          limit,
        });
        const jobs = [];
        let reachedEnd = rows.length < limit;
        for (const row of rows) {
          if (!String(row.key).startsWith(prefix)) {
            reachedEnd = true;
            break;
          }
          jobs.push(clone(row.value));
        }
        return {
          jobs,
          next_after_job_id: reachedEnd ? null : jobs.at(-1)?.job_id ?? null,
        };
      },
    );
  }

  async chatsOutsideHistoryGeneration(generationId: string) {
    await this.initialize();
    const generation = assertNonEmptyString(generationId, 'history generation_id');
    return this.storage.runTransaction(
      'readonly',
      [INGESTION_STORES.chats, INGESTION_STORES.historyJobs],
      async (tx) => {
        let afterKey: string | null = null;
        const missing: RawChat[] = [];
        while (true) {
          const page: { key: string; value: EntityEnvelope<ChatMaterial> }[] = await tx.getPage(
            INGESTION_STORES.chats, { afterKey, limit: 100 },
          );
          for (const row of page) {
            if (row.value?.tombstone === true) continue;
            const member = await tx.get(
              INGESTION_STORES.historyJobs,
              `${generation}:conversation:${row.key}`,
            );
            if (
              member === undefined
              || member.kind !== 'conversation'
              || member.generation_id !== generation
            ) missing.push(row.value);
          }
          if (page.length < 100) return missing;
          afterKey = last(page).key;
        }
      },
    );
  }

  async conversationJobs(generationId: string, ids: string[]) {
    await this.initialize();
    return this.storage.runTransaction('readonly', [INGESTION_STORES.historyJobs], async tx => {
      const jobs = new Map<string, Extract<HistoryJob, { kind: 'conversation' }>>();
      for (const id of ids) {
        const job = await tx.get(INGESTION_STORES.historyJobs, `${generationId}:conversation:${id}`);
        if (job?.kind === 'conversation' && job.generation_id === generationId) jobs.set(id, job);
      }
      return jobs;
    });
  }

  async refusedVersion(chatId: string) {
    return this.storage.runTransaction('readonly', [INGESTION_STORES.recoveryGaps],
      async tx => (await tx.get(INGESTION_STORES.recoveryGaps, chatId))?.refused_version);
  }

  /**
   * Removes what every reading but the current one left: the evidence, then the chats of each
   * list, then the list. Each page is its own transaction, so the next run goes on from there.
   */
  async removeReplacedReadings(lists: InventoryJob[], current: InventoryJob | undefined, guard: TransactionGuard = {}) {
    // A list that closed before its end reads no chats, but it says when to try again.
    const reading = current && (current.phase !== 'closed' || current.boundary === 'inventory_end')
      ? current.generation_id : null;
    const replaced = lists.filter(list => list.generation_id !== reading);
    if (!replaced.length) return;
    let removed = REPLACED_ROWS_PER_PAGE;
    while (removed === REPLACED_ROWS_PER_PAGE) removed = await this.queueMutation(async () => {
      const result = await this.storage.runTransaction('readwrite', [
        INGESTION_STORES.meta, INGESTION_STORES.coverageEvidence,
      ], async tx => {
        const meta = cloneMetaForWrite(await tx.get(INGESTION_STORES.meta, INGESTION_META_KEY));
        const page = await tx.getPageFromIndex(
          INGESTION_STORES.coverageEvidence, COVERAGE_SOURCE_SEQUENCE_INDEX, { limit: REPLACED_ROWS_PER_PAGE },
        );
        // In the order of delivery, the current reading comes after all that it replaced.
        const old = page.filter(({ value }) => value.evidence.generation_id !== reading);
        for (const { key } of old) await tx.delete(INGESTION_STORES.coverageEvidence, key);
        meta.entity_counts.coverage_evidence -= old.length;
        await tx.put(INGESTION_STORES.meta, meta, INGESTION_META_KEY);
        return { meta, removed: old.length };
      }, guard);
      this.meta = clone(result.meta);
      return result.removed;
    });
    for (const list of replaced) {
      const prefix = `${list.generation_id}:conversation:`;
      removed = REPLACED_ROWS_PER_PAGE;
      while (removed === REPLACED_ROWS_PER_PAGE) removed = await this.queueMutation(() => this.storage.runTransaction(
        'readwrite', [INGESTION_STORES.historyJobs], async tx => {
          const page = await tx.getPage(
            INGESTION_STORES.historyJobs, { afterKey: prefix, limit: REPLACED_ROWS_PER_PAGE },
          );
          const chats = page.filter(({ key }) => key.startsWith(prefix));
          for (const { key } of chats) await tx.delete(INGESTION_STORES.historyJobs, key);
          if (chats.length < REPLACED_ROWS_PER_PAGE && list.job_id !== current?.job_id) {
            await tx.delete(INGESTION_STORES.historyJobs, list.job_id);
          }
          return chats.length;
        }, guard,
      ));
    }
  }

  async chatIds() {
    await this.initialize();
    return this.storage.runTransaction(
      'readonly',
      [INGESTION_STORES.chats],
      async (tx) => {
        const ids = [];
        let afterKey: string | null = null;
        while (true) {
          const page: { key: string; value: EntityEnvelope<ChatMaterial> }[] = await tx.getPage(
            INGESTION_STORES.chats, { afterKey, limit: 100 },
          );
          for (const row of page) {
            if (row.value?.tombstone !== true) ids.push(row.key);
          }
          if (page.length < 100) break;
          afterKey = last(page).key;
        }
        return ids;
      },
    );
  }

  async coverageEvidenceForGeneration(generationId: string) {
    await this.initialize();
    const prefix = `${generationId}:`;
    const values = [];
    let after: string | null = null;
    while (true) {
      const page = await this.storage.runTransaction(
        'readonly',
        [INGESTION_STORES.coverageEvidence],
        (tx) => tx.getPage(
          INGESTION_STORES.coverageEvidence,
          { afterKey: after, limit: 100 },
        ),
      );
      for (const row of page) {
        if (String(row.key).startsWith(prefix)) values.push(clone(row.value.evidence));
      }
      if (page.length < 100) return values;
      after = last(page).key;
    }
  }

  /**
   * Atomically commits one normalized signer page. The upstream cursor advances
   * only after every material entity, evidence event, sequence, and outbox row commits.
   */
  async commitPage({
    jobId,
    expectedAccountEpoch,
    expectedLeaseToken,
    changes = [],
    evidence = [],
    nextCursor = null,
    boundary = null,
    jobPatch = {},
    spawnJobs = [],
    repair,
    checkId = null,
    validateAuthorization = null,
    signal = null,
    assertCurrent = null,
  }: CommitPageOptions) {
    return this.queueMutation(async () => {
      const result = await this.storage.runTransaction(
        'readwrite',
        [
          INGESTION_STORES.meta,
          INGESTION_STORES.outbox,
          INGESTION_STORES.pendingBodies,
          INGESTION_STORES.chats,
          INGESTION_STORES.messages,
          INGESTION_STORES.recoveryGaps,
          INGESTION_STORES.coverageEvidence,
          INGESTION_STORES.historyJobs,
        ],
        async (tx) => {
          if (validateAuthorization !== null) await validateAuthorization();
          const meta = cloneMetaForWrite(await tx.get(INGESTION_STORES.meta, INGESTION_META_KEY));
          if (meta.account_epoch !== expectedAccountEpoch) throw new Error('Account epoch changed');
          requireRecoveryScan(meta);
          const job = await tx.get(INGESTION_STORES.historyJobs, jobId);
          if (job === undefined || job.lease_token !== expectedLeaseToken) {
            throw new Error('History job lease is stale');
          }
          const appended = [];
          for (const change of changes) {
            const prepared = ['inventory', 'catchup'].includes(job.kind) && change.type === 'chat.upsert'
              ? { ...change, chat: inventoryChatMaterial(
                materialFromEnvelope<ChatMaterial>(await tx.get(INGESTION_STORES.chats, change.chat.chat_id)),
                change.chat,
              ) }
              : change;
            const item = await appendChange(tx, meta, this.now, prepared, 'signer', this.idFactory(), checkId);
            if (item !== null) appended.push(item);
          }
          const materialSequence = meta.last_source_seq;
          if (job.kind === 'conversation' && 'phase' in jobPatch && jobPatch.phase === 'complete') {
            const empty = job.cursor === null && changes.length === 0;
            for (const id of job.required_heads ?? []) await requireHead(tx, meta, job.conversation_id, id, empty);
          }
          for (const rawEvidence of evidence) {
            const itemEvidence = typeof rawEvidence === 'function' ? rawEvidence(materialSequence, job) : rawEvidence;
            if (itemEvidence.type === 'check.chat_reconciled' && itemEvidence.target_head.message_id) {
              const empty = job.kind === 'catchup' && job.frozen[itemEvidence.chat_id]?.cursor === null && changes.length === 0;
              await requireHead(tx, meta, itemEvidence.chat_id, itemEvidence.target_head.message_id, empty);
            }
            const item = await appendChange(
              tx,
              meta,
              this.now,
              { type: 'coverage.observed', evidence: itemEvidence },
              'signer',
              this.idFactory(),
              checkId,
            );
            if (item !== null) appended.push(item);
          }
          if (this.invalidated) throw new Error('Account partition was invalidated');
          if (repair) {
            const current = await tx.get(INGESTION_STORES.historyJobs, repair.conversation.job_id);
            if (job.kind !== 'catchup' || current?.kind !== 'conversation'
              || !sameHistoryJob(current, repair.conversation) || current.account_epoch !== meta.account_epoch
              || current.generation_id !== job.coverage_generation_id || job.queue[0] !== current.conversation_id
              || current.authorization_revision !== job.authorization_revision
              || current.authorized_platform_creator_id !== job.authorized_platform_creator_id) {
              throw new InvariantViolation('history_job_conflict', 'Check no longer owns the conversation');
            }
            const target = job.frozen[current.conversation_id]?.target.message_id;
            if (target) current.required_heads = [...new Set([...(current.required_heads ?? []), target])];
            // A queued page can outlive a refusal by the reading. Retain its
            // evidence, retry schedule and version fence together.
            if (current.phase !== 'failed') {
              const item = await appendChange(tx, meta, this.now, { type: 'coverage.observed', evidence: {
                type: 'conversation.head_reconciled', generation_id: current.generation_id,
                conversation_id: current.conversation_id, reconciled_through: null,
              } }, 'signer', this.idFactory(), checkId);
              if (item) appended.push(item);
              current.repair_since = current.phase === 'complete' ? repair.since
                : current.repair_since == null ? null : Math.min(current.repair_since, repair.since);
              current.phase = 'history';
              current.lease_token = job.lease_token;
              current.cursor = current.boundary = null;
              current.head_reconciled = false;
            }
            await tx.put(INGESTION_STORES.historyJobs, current);
          }
          const nextJob = clone(job);
          Object.assign(nextJob, clone(jobPatch), {
            ...(job.kind === 'catchup' ? { final_source_seq: meta.last_source_seq } : {}),
            cursor: nextCursor,
            boundary,
            committed_pages: (job.committed_pages ?? 0) + 1,
            updated_at: new Date().toISOString(),
          });
          await tx.put(INGESTION_STORES.historyJobs, nextJob);
          if (job.kind === 'conversation' && 'refused_version' in jobPatch) {
            await setRefusedVersion(tx, job.conversation_id, jobPatch.refused_version ?? null);
          }
          if (nextJob.kind === 'inventory' && nextJob.phase === 'closed' && nextJob.boundary === 'inventory_end') {
            const control = await tx.get(INGESTION_STORES.historyJobs, 'catchup:control');
            if (control?.kind === 'catchup_control' && control.recovering) {
              delete control.recovering;
              await tx.put(INGESTION_STORES.historyJobs, control);
            }
          }
          for (const spawned of spawnJobs) {
            if (spawned.account_epoch !== meta.account_epoch) {
              throw new Error('Spawned history job account epoch is stale');
            }
            const existingSpawn = await tx.get(INGESTION_STORES.historyJobs, spawned.job_id);
            if (existingSpawn === undefined) {
              await tx.put(INGESTION_STORES.historyJobs, clone(spawned));
            } else if (!sameHistoryJob(existingSpawn, spawned)) {
              throw new InvariantViolation(
                'history_job_conflict',
                `History job ${spawned.job_id} was reused with conflicting state`,
              );
            } else if (existingSpawn.kind === 'conversation' && existingSpawn.phase !== 'complete'
              && spawned.kind === 'conversation' && spawned.required_heads?.length) {
              existingSpawn.required_heads = [...new Set([...(existingSpawn.required_heads ?? []), ...spawned.required_heads])];
              await tx.put(INGESTION_STORES.historyJobs, existingSpawn);
            }
          }
          if (validateAuthorization !== null) await validateAuthorization();
          if (meta.account_epoch !== expectedAccountEpoch) throw new Error('Account epoch changed');
          await tx.put(INGESTION_STORES.meta, meta, INGESTION_META_KEY);
          if (this.invalidated) throw new Error('Account partition was invalidated');
          if (validateAuthorization !== null) await validateAuthorization();
          return { meta, job: nextJob, appended };
        },
        { signal, assertCurrent },
      );
      this.meta = clone(result.meta);
      return { job: clone(result.job), items: result.appended.map(clone) };
    });
  }

  /** Reconcile an authoritative checkpoint before allowing any more deltas. */
  async reconcileCheckpoint(
    committed: number,
    { snapshotRequired = false, stagedId = null, refusedCoverage = false, advertised }: {
      snapshotRequired?: boolean; stagedId?: string | null; refusedCoverage?: boolean; advertised?: number;
    } = {},
    controls: TransactionGuard = {},
  ) {
    return this.queueMutation(async () => {
      const result = await this.storage.runTransaction('readwrite', [
        INGESTION_STORES.meta, INGESTION_STORES.outbox, INGESTION_STORES.pendingBodies, INGESTION_STORES.confirmedChats,
        INGESTION_STORES.historyJobs, INGESTION_STORES.coverageEvidence, INGESTION_STORES.recoveryGaps,
        INGESTION_STORES.snapshotManifests, INGESTION_STORES.snapshotChunks,
      ], async tx => {
        controls.assertCurrent?.();
        const meta = cloneMetaForWrite(await tx.get(INGESTION_STORES.meta, INGESTION_META_KEY));
        validateCheckpoint(meta, committed);
        // An old socket can close after its acknowledgement transaction commits
        // but before its caller updates the identity used to send the next hello.
        if (advertised !== undefined && advertised !== meta.acknowledged_source_seq) {
          return { meta, rebind: true };
        }
        const rollback = committed < meta.acknowledged_source_seq;
        await advanceCheckpoint(tx, meta, committed);
        const pending = meta.pending_snapshot;
        const resumeRefusal = !rollback && pending?.snapshot_id === stagedId && pending.through_seq === committed + 1;
        const refusal = refusedCoverage || resumeRefusal;
        if (refusal) {
          const refused = await tx.get(INGESTION_STORES.outbox, committed + 1);
          if (rollback || refused?.change.type !== 'coverage.observed') {
            throw new Error('Expected the next pending event to be refused coverage');
          }
        }
        const through = meta.acknowledged_source_seq + (refusal ? 1 : 0);
        const repair = rollback || refusal;
        const required = snapshotRequired || stagedId !== null || repair;
        // A vanished refusal upload must be proved again by replaying the
        // original delta. Only a matching stage can resume that exception.
        if (!required || pending?.through_seq !== through
          || pending.rollback_checkpoint !== (rollback ? committed : undefined)
          || repair !== (pending.discard_coverage_through_seq !== undefined)) {
          await clearSnapshot(tx, meta);
        }
        if (required && !meta.pending_snapshot) {
          if (rollback) meta.recovery_floor_seq = meta.acknowledged_source_seq;
          if (repair) await resetHistory(tx, meta);
          await startSnapshot(tx, meta, this.idFactory(), through, repair, rollback ? committed : undefined);
        }
        await tx.put(INGESTION_STORES.meta, meta, INGESTION_META_KEY);
        if (this.invalidated) throw new Error('Account partition was invalidated');
        controls.assertCurrent?.();
        return { meta, rebind: false };
      }, controls);
      this.meta = clone(result.meta);
      return { ...this.identityState(), rebind: result.rebind };
    });
  }

  async createSnapshot(snapshotId = this.idFactory(), controls: TransactionGuard = {}) {
    return this.queueMutation(async () => {
      const result = await this.storage.runTransaction('readwrite', [
        INGESTION_STORES.meta, INGESTION_STORES.snapshotManifests,
      ], async tx => {
        controls.assertCurrent?.();
        const meta = cloneMetaForWrite(await tx.get(INGESTION_STORES.meta, INGESTION_META_KEY));
        if (meta.pending_snapshot) {
          const manifest = await tx.get(INGESTION_STORES.snapshotManifests, meta.pending_snapshot.snapshot_id);
          if (!manifest) throw new Error('Pending snapshot manifest is missing');
          return { manifest, meta };
        }
        const manifest = await startSnapshot(tx, meta, snapshotId);
        await tx.put(INGESTION_STORES.meta, meta, INGESTION_META_KEY);
        if (this.invalidated) throw new Error('Account partition was invalidated');
        return { manifest, meta };
      }, controls);
      this.meta = clone(result.meta);
      return clone(result.manifest);
    });
  }

  async buildNextSnapshotChunk(controls: TransactionGuard = {}) {
    return this.queueMutation(async () => {
      const result = await this.storage.runTransaction(
        'readwrite',
        [
          INGESTION_STORES.meta,
          INGESTION_STORES.confirmedChats,
          INGESTION_STORES.chats,
          INGESTION_STORES.messages,
          INGESTION_STORES.recoveryGaps,
          INGESTION_STORES.snapshotManifests,
          INGESTION_STORES.snapshotChunks,
        ],
        async (tx) => {
          controls.assertCurrent?.();
          const meta = cloneMetaForWrite(await tx.get(INGESTION_STORES.meta, INGESTION_META_KEY));
          if (meta.pending_snapshot === null) throw new Error('No pending snapshot');
          const manifest = await tx.get(
            INGESTION_STORES.snapshotManifests,
            meta.pending_snapshot.snapshot_id,
          );
          if (manifest === undefined) throw new Error('Pending snapshot manifest is missing');
          if (manifest.state === 'ready') return { manifest, chunk: null, meta };

          const kind = SNAPSHOT_KINDS[manifest.scan_kind_index];
          if (kind === undefined) throw new Error('Invalid snapshot scan position');
          const store = kind === 'chat' ? INGESTION_STORES.confirmedChats : INGESTION_STORES.messages;
          const page = await tx.getPage(store, {
            afterKey: manifest.scan_after_key, limit: SNAPSHOT_MAX_RECORDS,
          });
          const records: SnapshotRecord[] = [];
          const missingByChat = new Map<string, number>();
          let consumedKey = manifest.scan_after_key;
          for (const row of page) {
            const record = snapshotRecord(row.value, manifest.through_seq);
            if (!record) {
              // Mark each live receipt only once, even on overlapping restores.
              // A newer pending delta already carries the wording for replay.
              const receipt = row.value;
              if (manifest.rollback_checkpoint !== undefined && 'message_id' in receipt && !receipt.tombstone
                && !receipt.missing && receipt.last_source_seq > manifest.rollback_checkpoint
                && receipt.last_source_seq <= manifest.through_seq
                && !(meta.deletion_revision && (await tx.get(INGESTION_STORES.chats, receipt.chat_id))?.tombstone)) {
                await tx.put(INGESTION_STORES.messages, { ...receipt, missing: true });
                missingByChat.set(receipt.chat_id, (missingByChat.get(receipt.chat_id) ?? 0) + 1);
              }
              consumedKey = row.key;
              continue;
            }
            if (encodedBytes(record) > SNAPSHOT_MAX_RECORD_BYTES) {
              throw new InvariantViolation(
                'snapshot_record_oversize',
                `${kind} ${String(row.key)} exceeds 384 KiB`,
              );
            }
            const candidate = [...records, record];
            if (records.length > 0 && encodedBytes({ records: candidate }) > SNAPSHOT_TARGET_BYTES) {
              break;
            }
            records.push(record);
            consumedKey = row.key;
          }

          for (const [chatId, count] of missingByChat) await adjustMissingCount(tx, meta, chatId, count);
          let chunk: SnapshotChunk | null = null;
          if (records.length > 0) {
            chunk = {
              key: snapshotChunkKey(manifest.snapshot_id, manifest.next_chunk_index),
              snapshot_id: manifest.snapshot_id,
              chunk_index: manifest.next_chunk_index,
              entity_kind: kind,
              records,
            };
            await tx.put(INGESTION_STORES.snapshotChunks, chunk);
            manifest.next_chunk_index += 1;
            manifest.record_counts[STORE_FOR_KIND[kind]] += records.length;
          }
          manifest.scan_after_key = consumedKey;
          const end = page.at(-1);
          const consumedWholePage = end === undefined || consumedKey === end.key;
          if (consumedWholePage && page.length < SNAPSHOT_MAX_RECORDS) {
            manifest.scan_kind_index += 1;
            manifest.scan_after_key = null;
          }
          if (manifest.scan_kind_index >= SNAPSHOT_KINDS.length) {
            manifest.state = 'ready';
            manifest.chunk_count = manifest.next_chunk_index;
            meta.pending_snapshot.state = 'ready';
          }
          if (this.invalidated) throw new Error('Account partition was invalidated');
          await tx.put(INGESTION_STORES.snapshotManifests, manifest);
          await tx.put(INGESTION_STORES.meta, meta, INGESTION_META_KEY);
          return { manifest, chunk, meta };
        },
        controls,
      );
      this.meta = clone(result.meta);
      return { manifest: clone(result.manifest), chunk: clone(result.chunk) };
    });
  }

  async prepareSnapshot(snapshotId = this.idFactory(), controls: TransactionGuard = {}) {
    let manifest = await this.createSnapshot(snapshotId, controls);
    while (manifest.state !== 'ready') {
      ({ manifest } = await this.buildNextSnapshotChunk(controls));
    }
    return manifest;
  }

  async snapshotBeginFrame(replaces: string | null = null) {
    await this.initialize();
    const manifest = await this.currentSnapshotManifest();
    if (manifest?.state !== 'ready' || manifest.chunk_count === null) throw new Error('Snapshot chunks are not finalized');
    return {
      frame_kind: 'begin' as const,
      snapshot_id: manifest.snapshot_id,
      through_seq: manifest.through_seq,
      ...(replaces !== null ? { replaces_snapshot_id: replaces } : {}),
      ...(manifest.discard_coverage_through_seq !== undefined
        ? { discard_coverage_through_seq: manifest.discard_coverage_through_seq } : {}),
      chunk_count: manifest.chunk_count,
      record_counts: clone(manifest.record_counts),
      max_frame_bytes: SNAPSHOT_MAX_FRAME_BYTES,
    };
  }

  async snapshotChunkFrame(chunkIndex: number) {
    await this.initialize();
    const manifest = await this.currentSnapshotManifest();
    if (manifest?.state !== 'ready' || manifest.chunk_count === null) throw new Error('Snapshot chunks are not finalized');
    const chunk = await this.storage.runTransaction(
      'readonly',
      [INGESTION_STORES.snapshotChunks],
      (tx) => tx.get(
        INGESTION_STORES.snapshotChunks,
        snapshotChunkKey(manifest.snapshot_id, chunkIndex),
      ),
    );
    if (chunk === undefined) throw new Error(`Snapshot chunk ${chunkIndex} is missing`);
    return {
      frame_kind: 'chunk' as const,
      snapshot_id: manifest.snapshot_id,
      chunk_index: chunk.chunk_index,
      entity_kind: chunk.entity_kind,
      records: clone(chunk.records),
    };
  }

  async snapshotCommitFrame() {
    const manifest = await this.currentSnapshotManifest();
    if (manifest?.state !== 'ready' || manifest.chunk_count === null) throw new Error('Snapshot chunks are not finalized');
    return {
      frame_kind: 'commit' as const,
      snapshot_id: manifest.snapshot_id,
      chunk_count: manifest.chunk_count,
    };
  }

  async currentSnapshotManifest() {
    const { pending_snapshot: pending } = await this.initialize();
    if (pending === null) return null;
    return this.storage.runTransaction(
      'readonly',
      [INGESTION_STORES.snapshotManifests],
      async (tx) => clone(await tx.get(
        INGESTION_STORES.snapshotManifests,
        pending.snapshot_id,
      )),
    );
  }

  async acknowledge(
    committedSourceSeq: number,
    snapshotId: string | null = null,
    snapshotProgress: SnapshotProgress | null = null,
    controls: TransactionGuard = {},
  ) {
    return this.queueMutation(async () => {
      const meta = await this.storage.runTransaction('readwrite', [
        INGESTION_STORES.meta, INGESTION_STORES.outbox, INGESTION_STORES.pendingBodies, INGESTION_STORES.confirmedChats,
        INGESTION_STORES.snapshotManifests, INGESTION_STORES.snapshotChunks,
      ], async tx => {
        const state = cloneMetaForWrite(await tx.get(INGESTION_STORES.meta, INGESTION_META_KEY));
        validateCheckpoint(state, committedSourceSeq);
        if (snapshotProgress !== null) {
          if (snapshotId !== snapshotProgress.snapshot_id || state.pending_snapshot?.snapshot_id !== snapshotId) {
            throw new Error('Snapshot acknowledgement identity does not match');
          }
          const manifest = await tx.get(INGESTION_STORES.snapshotManifests, snapshotId);
          const next = snapshotProgress.next_expected_chunk_index;
          if (manifest?.state !== 'ready' || manifest.chunk_count === null || !Number.isSafeInteger(next)
            || next < 0 || next > manifest.chunk_count) throw new Error('Invalid snapshot progress');
          state.pending_snapshot.next_expected_chunk_index = next;
          if (snapshotProgress.committed) {
            if (committedSourceSeq !== manifest.through_seq) {
              throw new Error('Snapshot commit acknowledgement does not cover the manifest');
            }
            await clearSnapshot(tx, state);
            await advanceCheckpoint(tx, state, committedSourceSeq);
          }
        } else {
          if (snapshotId !== null || state.pending_snapshot && committedSourceSeq > state.acknowledged_source_seq) {
            throw new Error('Expected a snapshot commit acknowledgement');
          }
          await advanceCheckpoint(tx, state, committedSourceSeq);
        }
        await tx.put(INGESTION_STORES.meta, state, INGESTION_META_KEY);
        if (this.invalidated) throw new Error('Account partition was invalidated');
        controls.assertCurrent?.();
        return state;
      }, controls);
      this.meta = clone(meta);
      return {
        snapshotAcknowledged: snapshotProgress?.committed === true,
        committedSourceSeq: meta.acknowledged_source_seq,
      };
    });
  }

  async loadAppliedConfig() {
    await this.initialize();
    return this.storage.runTransaction(
      'readonly',
      [INGESTION_STORES.config],
      async (tx) => clone((await tx.get(INGESTION_STORES.config, APPLIED_CONFIG_KEY))?.document ?? null),
    );
  }

  async saveAppliedConfig(document: AgentConfigDocumentResponse, controls: TransactionGuard = {}) {
    return this.queueMutation(async () => {
      const result = await this.storage.runTransaction(
        'readwrite',
        [INGESTION_STORES.meta, INGESTION_STORES.config],
        async (tx) => {
          const meta = cloneMetaForWrite(await tx.get(INGESTION_STORES.meta, INGESTION_META_KEY));
          await tx.put(INGESTION_STORES.config, {
            key: APPLIED_CONFIG_KEY,
            document: clone(document),
          });
          meta.applied_config_revision = document.config_revision;
          await tx.put(INGESTION_STORES.meta, meta, INGESTION_META_KEY);
          if (this.invalidated) throw new Error('Account partition was invalidated');
          return meta;
        },
        controls,
      );
      controls.assertCurrent?.();
      this.meta = clone(result);
    });
  }

  async clearAppliedConfig() {
    return this.queueMutation(async () => {
      const result = await this.storage.runTransaction(
        'readwrite',
        [INGESTION_STORES.meta, INGESTION_STORES.config],
        async (tx) => {
          const meta = cloneMetaForWrite(await tx.get(INGESTION_STORES.meta, INGESTION_META_KEY));
          await tx.delete(INGESTION_STORES.config, APPLIED_CONFIG_KEY);
          meta.applied_config_revision = null;
          await tx.put(INGESTION_STORES.meta, meta, INGESTION_META_KEY);
          if (this.invalidated) throw new Error('Account partition was invalidated');
          return meta;
        },
      );
      this.meta = clone(result);
    });
  }

  invalidateAccountEpoch() {
    this.invalidated = true;
    const invalidate = this.writeChain.then(() => this.storage.runTransaction(
      'readwrite',
      [INGESTION_STORES.meta],
      async (tx) => {
        const meta = cloneMetaForWrite(await tx.get(INGESTION_STORES.meta, INGESTION_META_KEY));
        meta.account_epoch += 1;
        await tx.put(INGESTION_STORES.meta, meta, INGESTION_META_KEY);
        this.meta = clone(meta);
      },
    ));
    this.writeChain = invalidate.then(() => undefined, () => undefined);
    return invalidate;
  }

  protected async queueMutation<T>(operation: () => Promise<T>) {
    await this.initialize();
    if (this.invalidated) throw new Error('Account partition was invalidated');
    const write = this.writeChain.then(() => {
      if (this.invalidated) throw new Error('Account partition was invalidated');
      return operation();
    });
    this.writeChain = write.then(() => undefined, () => undefined);
    return write;
  }
}
