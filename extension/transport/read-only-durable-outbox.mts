import {
  InvariantViolation,
  entityForChange,
  mergeChat,
  mergeMessage,
} from './entity-merge.mts';
import { inventoryChatMaterial } from './inventory-chat-normalization.mts';
import { assertDeliveryFresh, DELIVERY_RECEIPT_SCHEMA, DELIVERY_RECEIPT_RETENTION_MS } from './delivery-acceptance-core.mts';
import type { CoverageEvidence, RawChat, RawIngestChange } from '../protocol/read-only-validation.mts';
import type { AgentConfigDocumentResponse } from '../protocol/types.mts';
import type { CatchupControl, HistoryJob } from './acquisition-types.mts';
import type {
  ChatMaterial, CommitPageOptions, DeliveryInput, DeliveryResult, EntityEnvelope, EntityKind, IngestionMeta,
  IngestionStorage, IngestionTransaction, Material, MessageMaterial, Origin, OutboxItem, SnapshotChunk, SnapshotManifest,
  SnapshotProgress, SnapshotRecord, TransactionGuard, ValidateAuthorization,
} from './ingestion-types.mts';

const clone = <T,>(value: T) => structuredClone(value);

export const INGESTION_STATE_VERSION = 2;
export const INGESTION_META_KEY = 'state';
export const APPLIED_CONFIG_KEY = 'active';
export const SNAPSHOT_MAX_FRAME_BYTES = 524_288;
export const SNAPSHOT_TARGET_BYTES = 458_752;
export const SNAPSHOT_MAX_RECORD_BYTES = 393_216;
export const SNAPSHOT_MAX_RECORDS = 100;
export const COVERAGE_SOURCE_SEQUENCE_INDEX = 'last_source_seq';

export const INGESTION_STORES = Object.freeze({
  meta: 'meta',
  outbox: 'outbox',
  chats: 'chats',
  messages: 'messages',
  coverageEvidence: 'coverage_evidence',
  historyJobs: 'history_jobs',
  config: 'config',
  deliveryReceipts: 'delivery_receipts',
  snapshotManifests: 'snapshot_manifests',
  snapshotChunks: 'snapshot_chunks',
  snapshotOverrides: 'snapshot_overrides',
  credentials: 'credentials',
});

const SNAPSHOT_KINDS = Object.freeze(['chat', 'message', 'coverage_evidence'] as const);
const STORE_FOR_KIND = Object.freeze({
  chat: INGESTION_STORES.chats,
  message: INGESTION_STORES.messages,
  coverage_evidence: INGESTION_STORES.coverageEvidence,
});

function encodedBytes(value: unknown) {
  return new TextEncoder().encode(JSON.stringify(value)).byteLength;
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
    applied_config_revision: null,
    outbox_count: 0,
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
    || !Number.isSafeInteger(meta.outbox_count)
    || meta.outbox_count < 0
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
    case 'check.chat_reconciled': return `${generation}:check:chat:${assertNonEmptyString(evidence.chat_id, 'chat_id')}`;
    case 'check.inventory_closed': return `${generation}:check:inventory`;
    case 'check.completed': return `${generation}:check:completed`;
    case 'check.abandoned': return `${generation}:check:abandoned`;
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

function snapshotOverrideKey(kind: EntityKind, id: string) {
  return `${kind}:${id}`;
}

function snapshotChunkKey(snapshotId: string, chunkIndex: number) {
  return `${snapshotId}:${String(chunkIndex).padStart(8, '0')}`;
}

function snapshotRecord(envelope: EntityEnvelope): SnapshotRecord {
  const material = materialFromEnvelope<Material>(envelope);
  if (material === null) throw new Error('Snapshot record is missing');
  if ('evidence' in material) return clone(material.evidence);
  if (!('message_id' in material)) {
    return material.tombstone === true
      ? { tombstone: true, chat_id: material.chat_id }
      : { tombstone: false, chat: material };
  }
  return material.tombstone === true
    ? { tombstone: true, message_id: material.message_id, chat_id: material.chat_id }
    : { tombstone: false, message: material };
}

async function preserveSnapshotOverride(
  tx: IngestionTransaction, meta: IngestionMeta, kind: EntityKind, id: string, existing: EntityEnvelope | undefined,
) {
  const pending = meta.pending_snapshot;
  if (
    pending === null
    || pending.state !== 'building'
    || existing === undefined
    || existing === null
    || existing.last_source_seq > pending.through_seq
  ) return;
  const key = snapshotOverrideKey(kind, id);
  const saved = await tx.get(INGESTION_STORES.snapshotOverrides, key);
  if (saved === undefined) {
    await tx.put(INGESTION_STORES.snapshotOverrides, {
      key,
      snapshot_id: pending.snapshot_id,
      kind,
      entity_id: id,
      envelope: clone(existing),
    });
  }
}

async function applyCoverageEvidence(
  tx: IngestionTransaction, meta: IngestionMeta, value: CoverageEvidence, sourceSeq: number, origin: Origin,
) {
  const evidence = clone(value);
  const key = evidenceKey(evidence);
  const existing = await tx.get(INGESTION_STORES.coverageEvidence, key);
  if (existing !== undefined) {
    if (exactlyEqual(existing.evidence, evidence)) return { action: 'noop', key };
    if (evidence.type !== 'conversation.head_reconciled') throw new InvariantViolation(
      'evidence_conflict',
      `Coverage evidence ${key} was reused with conflicting material`,
    );
    await preserveSnapshotOverride(tx, meta, 'coverage_evidence', key, existing);
  }
  await tx.put(INGESTION_STORES.coverageEvidence, {
    evidence_key: key,
    evidence,
    // Keep a replaceable head in its original snapshot slot, even across a
    // partially built chunk. The delta still carries its own new sequence.
    last_source_seq: existing?.last_source_seq ?? sourceSeq,
    last_origin: origin,
  });
  if (existing === undefined) meta.entity_counts.coverage_evidence += 1;
  return { action: existing === undefined ? 'insert' : 'replace', key };
}

async function applyEntityChange(
  tx: IngestionTransaction, meta: IngestionMeta, change: RawIngestChange, sourceSeq: number, origin: Origin,
) {
  const entity = entityForChange(change);
  if (entity.kind === 'coverage_evidence') {
    return applyCoverageEvidence(tx, meta, entity.value, sourceSeq, origin);
  }
  const storeName = STORE_FOR_KIND[entity.kind];
  const existing = await tx.get(storeName, entity.id);
  const existingMaterial = materialFromEnvelope<ChatMaterial | MessageMaterial>(existing);
  let result;
  if (entity.kind === 'chat') {
    if (existingMaterial && 'message_id' in existingMaterial) throw new Error('Invalid stored chat');
    result = mergeChat(existingMaterial, entity.value);
  } else {
    if (existingMaterial && !('message_id' in existingMaterial)) throw new Error('Invalid stored message');
    result = mergeMessage(existingMaterial, entity.value);
  }
  if (result.action === 'noop') return result;
  await preserveSnapshotOverride(tx, meta, entity.kind, entity.id, existing);
  await tx.put(storeName, {
    ...clone(result.value),
    last_source_seq: sourceSeq,
    last_origin: origin,
  });
  if (existing === undefined) meta.entity_counts[storeName] += 1;
  return result;
}

async function appendChange(
  tx: IngestionTransaction, meta: IngestionMeta, change: RawIngestChange,
  origin: Origin, eventId: string, checkId: string | null = null,
): Promise<OutboxItem | null> {
  const candidateSeq = meta.last_source_seq + 1;
  const merged = await applyEntityChange(tx, meta, change, candidateSeq, origin);
  if (merged.action === 'noop') return null;
  const item = {
    event_id: eventId,
    source_seq: candidateSeq,
    acquisition_origin: origin,
    ...(checkId === null ? {} : { check_id: checkId }),
    change: clone(change),
  };
  await tx.put(INGESTION_STORES.outbox, item);
  meta.last_source_seq = candidateSeq;
  meta.outbox_count += 1;
  return item;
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
async function requireHead(tx: IngestionTransaction, chatId: string, messageId: string) {
  const message = await tx.get(INGESTION_STORES.messages, messageId);
  if (message?.chat_id !== chatId) throw new InvariantViolation('missing_head', 'Listed message is missing');
}

export interface OutboxOptions {
  storage: IngestionStorage;
  creatorAccountId: string;
  idFactory?: () => string;
}

/** Account-partitioned durable truth/outbox and bounded snapshot builder. */
export class DurableIngestOutbox {
  readonly creatorAccountId: string;
  readonly storage: IngestionStorage;
  readonly idFactory: () => string;
  meta: IngestionMeta | null = null;
  private initializing: Promise<Omit<IngestionMeta, 'version'>> | null = null;
  private writeChain = Promise.resolve();
  protected invalidated = false;

  constructor({
    storage,
    creatorAccountId,
    idFactory = () => crypto.randomUUID(),
  }: OutboxOptions) {
    if (typeof storage?.runTransaction !== 'function') {
      throw new Error('A transactional durable ingestion storage adapter is required');
    }
    this.creatorAccountId = assertNonEmptyString(creatorAccountId, 'creatorAccountId');
    this.storage = storage;
    this.idFactory = idFactory;
  }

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
    return this.storage.runTransaction(
      'readonly',
      [INGESTION_STORES.outbox],
      async (tx) => (await tx.getPage(
        INGESTION_STORES.outbox,
        { afterKey: afterSourceSeq, limit },
      )).map(({ value }) => clone(value)),
    );
  }

  /** Compatibility/testing helper; production transport uses entriesPage. */
  async entries() {
    const values = [];
    let after: number | null = null;
    while (true) {
      const page = await this.entriesPage(after, SNAPSHOT_MAX_RECORDS);
      values.push(...page);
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
        INGESTION_STORES.meta, INGESTION_STORES.outbox, INGESTION_STORES.chats,
        INGESTION_STORES.messages, INGESTION_STORES.historyJobs, INGESTION_STORES.coverageEvidence,
        INGESTION_STORES.snapshotOverrides, INGESTION_STORES.deliveryReceipts,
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
          : await appendChange(tx, meta, parentChange, 'passive', this.idFactory());
        const item = await appendChange(tx, meta, change, 'passive', delivery.delivery_id);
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
          INGESTION_STORES.chats,
          INGESTION_STORES.messages, INGESTION_STORES.historyJobs,
          INGESTION_STORES.coverageEvidence,
          INGESTION_STORES.snapshotOverrides,
        ],
        async (tx) => {
          const meta = cloneMetaForWrite(await tx.get(INGESTION_STORES.meta, INGESTION_META_KEY));
          const appended = await appendChange(tx, meta, change, origin, eventId);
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
          INGESTION_STORES.chats,
          INGESTION_STORES.messages, INGESTION_STORES.historyJobs,
          INGESTION_STORES.coverageEvidence,
          INGESTION_STORES.snapshotOverrides,
        ],
        async (tx) => {
          const meta = cloneMetaForWrite(await tx.get(INGESTION_STORES.meta, INGESTION_META_KEY));
          const parent = await appendChange(tx, meta, parentChange, origin, this.idFactory());
          const message = await appendChange(tx, meta, messageChange, origin, this.idFactory());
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
        const state: HistoryJob = await tx.get(INGESTION_STORES.historyJobs, 'catchup:control')
          ?? { job_id: 'catchup:control', kind: 'catchup_control', schema_version: 1,
            account_epoch: meta.account_epoch };
        if (this.invalidated) throw new Error('Account epoch changed');
        if (state.kind !== 'catchup_control') throw new Error('Invalid acquisition control row');
        state.account_epoch = meta.account_epoch;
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
          INGESTION_STORES.chats,
          INGESTION_STORES.messages,
          INGESTION_STORES.coverageEvidence,
          INGESTION_STORES.historyJobs,
          INGESTION_STORES.snapshotOverrides,
        ],
        async (tx) => {
          if (validateAuthorization !== null) await validateAuthorization();
          const meta = cloneMetaForWrite(await tx.get(INGESTION_STORES.meta, INGESTION_META_KEY));
          if (meta.account_epoch !== expectedAccountEpoch) throw new Error('Account epoch changed');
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
            const item = await appendChange(tx, meta, prepared, 'signer', this.idFactory(), checkId);
            if (item !== null) appended.push(item);
          }
          const materialSequence = meta.last_source_seq;
          if (job.kind === 'conversation' && 'phase' in jobPatch && jobPatch.phase === 'complete') {
            for (const id of job.required_heads ?? []) await requireHead(tx, job.conversation_id, id);
          }
          for (const rawEvidence of evidence) {
            const itemEvidence = typeof rawEvidence === 'function' ? rawEvidence(materialSequence, job) : rawEvidence;
            if (itemEvidence.type === 'check.chat_reconciled' && itemEvidence.target_head.message_id) {
              await requireHead(tx, itemEvidence.chat_id, itemEvidence.target_head.message_id);
            }
            const item = await appendChange(
              tx,
              meta,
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
              const item = await appendChange(tx, meta, { type: 'coverage.observed', evidence: {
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

  async createSnapshot(snapshotId = this.idFactory()) {
    await this.initialize();
    return this.queueMutation(async () => {
      const result = await this.storage.runTransaction(
        'readwrite',
        [
          INGESTION_STORES.meta,
          INGESTION_STORES.snapshotManifests,
          INGESTION_STORES.snapshotChunks,
          INGESTION_STORES.snapshotOverrides,
        ],
        async (tx) => {
          const meta = cloneMetaForWrite(await tx.get(INGESTION_STORES.meta, INGESTION_META_KEY));
          if (meta.pending_snapshot !== null) {
            const existing = await tx.get(
              INGESTION_STORES.snapshotManifests,
              meta.pending_snapshot.snapshot_id,
            );
            if (existing === undefined) throw new Error('Pending snapshot manifest is missing');
            return { manifest: existing, meta };
          }
          await tx.clear(INGESTION_STORES.snapshotChunks);
          await tx.clear(INGESTION_STORES.snapshotOverrides);
          const manifest: SnapshotManifest = {
            snapshot_id: snapshotId,
            through_seq: meta.last_source_seq,
            state: 'building',
            scan_kind_index: 0,
            scan_after_key: null,
            next_chunk_index: 0,
            chunk_count: null,
            record_counts: { chats: 0, messages: 0, coverage_evidence: 0 },
          };
          meta.pending_snapshot = {
            snapshot_id: snapshotId,
            through_seq: manifest.through_seq,
            state: 'building',
            next_expected_chunk_index: 0,
          };
          await tx.put(INGESTION_STORES.snapshotManifests, manifest);
          await tx.put(INGESTION_STORES.meta, meta, INGESTION_META_KEY);
          if (this.invalidated) throw new Error('Account partition was invalidated');
          return { manifest, meta };
        },
      );
      this.meta = clone(result.meta);
      return clone(result.manifest);
    });
  }

  async buildNextSnapshotChunk() {
    return this.queueMutation(async () => {
      const result = await this.storage.runTransaction(
        'readwrite',
        [
          INGESTION_STORES.meta,
          INGESTION_STORES.chats,
          INGESTION_STORES.messages,
          INGESTION_STORES.coverageEvidence,
          INGESTION_STORES.snapshotManifests,
          INGESTION_STORES.snapshotChunks,
          INGESTION_STORES.snapshotOverrides,
        ],
        async (tx) => {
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
          const page = kind === 'coverage_evidence'
            ? await tx.getPageFromIndex(
                STORE_FOR_KIND[kind],
                COVERAGE_SOURCE_SEQUENCE_INDEX,
                {
                  afterIndexKey: typeof manifest.scan_after_key === 'number' ? manifest.scan_after_key : null,
                  limit: SNAPSHOT_MAX_RECORDS,
                },
              )
            : await tx.getPage(STORE_FOR_KIND[kind], {
                afterKey: typeof manifest.scan_after_key === 'string' ? manifest.scan_after_key : null,
                limit: SNAPSHOT_MAX_RECORDS,
              });
          const records: SnapshotRecord[] = [];
          let consumedKey = manifest.scan_after_key;
          for (const row of page) {
            const override = await tx.get(
              INGESTION_STORES.snapshotOverrides,
              snapshotOverrideKey(kind, row.key),
            );
            const scanKey = 'indexKey' in row ? row.indexKey : row.key;
            const envelope = override?.snapshot_id === manifest.snapshot_id
              ? override.envelope
              : row.value.last_source_seq <= manifest.through_seq
                ? row.value
                : null;
            if (envelope === null) {
              consumedKey = scanKey;
              continue;
            }
            const record = snapshotRecord(envelope);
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
            consumedKey = scanKey;
          }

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
          const consumedWholePage = end === undefined || consumedKey === ('indexKey' in end ? end.indexKey : end.key);
          if (consumedWholePage && page.length < SNAPSHOT_MAX_RECORDS) {
            manifest.scan_kind_index += 1;
            manifest.scan_after_key = null;
          }
          if (manifest.scan_kind_index >= SNAPSHOT_KINDS.length) {
            manifest.state = 'ready';
            manifest.chunk_count = manifest.next_chunk_index;
            meta.pending_snapshot.state = 'ready';
            await tx.clear(INGESTION_STORES.snapshotOverrides);
          }
          if (this.invalidated) throw new Error('Account partition was invalidated');
          await tx.put(INGESTION_STORES.snapshotManifests, manifest);
          await tx.put(INGESTION_STORES.meta, meta, INGESTION_META_KEY);
          return { manifest, chunk, meta };
        },
      );
      this.meta = clone(result.meta);
      return { manifest: clone(result.manifest), chunk: clone(result.chunk) };
    });
  }

  async prepareSnapshot(snapshotId = this.idFactory()) {
    let manifest = await this.createSnapshot(snapshotId);
    while (manifest.state !== 'ready') {
      ({ manifest } = await this.buildNextSnapshotChunk());
    }
    return manifest;
  }

  async snapshotBeginFrame() {
    await this.initialize();
    const manifest = await this.currentSnapshotManifest();
    if (manifest?.state !== 'ready' || manifest.chunk_count === null) throw new Error('Snapshot chunks are not finalized');
    return {
      frame_kind: 'begin' as const,
      snapshot_id: manifest.snapshot_id,
      through_seq: manifest.through_seq,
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
      const result = await this.storage.runTransaction(
        'readwrite',
        [
          INGESTION_STORES.meta,
          INGESTION_STORES.outbox,
          INGESTION_STORES.snapshotManifests,
          INGESTION_STORES.snapshotChunks,
          INGESTION_STORES.snapshotOverrides,
        ],
        async (tx) => {
          const meta = cloneMetaForWrite(await tx.get(INGESTION_STORES.meta, INGESTION_META_KEY));
          if (!Number.isSafeInteger(committedSourceSeq) || committedSourceSeq > meta.last_source_seq) {
            throw new Error('Acknowledgment exceeds the locally recorded source sequence');
          }
          let snapshotAcknowledged = false;
          if (snapshotProgress !== null) {
            if (
              snapshotId !== snapshotProgress.snapshot_id
              || meta.pending_snapshot?.snapshot_id !== snapshotProgress.snapshot_id
            ) throw new Error('Snapshot acknowledgement identity does not match');
            meta.pending_snapshot.next_expected_chunk_index =
              snapshotProgress.next_expected_chunk_index;
            if (snapshotProgress.committed) {
              const manifest = await tx.get(
                INGESTION_STORES.snapshotManifests,
                snapshotProgress.snapshot_id,
              );
              if (manifest?.state !== 'ready' || manifest.chunk_count === null || committedSourceSeq < manifest.through_seq) {
                throw new Error('Snapshot commit acknowledgement does not cover the manifest');
              }
              for (let index = 0; index < manifest.chunk_count; index += 1) {
                await tx.delete(
                  INGESTION_STORES.snapshotChunks,
                  snapshotChunkKey(manifest.snapshot_id, index),
                );
              }
              await tx.delete(INGESTION_STORES.snapshotManifests, manifest.snapshot_id);
              await tx.clear(INGESTION_STORES.snapshotOverrides);
              meta.pending_snapshot = null;
              snapshotAcknowledged = true;
            }
          }

          const newCheckpoint = Math.max(meta.acknowledged_source_seq, committedSourceSeq);
          if (snapshotProgress === null || snapshotProgress.committed) {
            let after: number | null = null;
            while (true) {
              const page: { key: number; value: OutboxItem }[] = await tx.getPage(
                INGESTION_STORES.outbox, { afterKey: after, limit: 100 },
              );
              const removable = page.filter(({ key }) => key <= newCheckpoint);
              for (const row of removable) await tx.delete(INGESTION_STORES.outbox, row.key);
              meta.outbox_count -= removable.length;
              if (page.length < 100 || last(page).key > newCheckpoint) break;
              after = last(page).key;
            }
            meta.acknowledged_source_seq = newCheckpoint;
          }
          await tx.put(INGESTION_STORES.meta, meta, INGESTION_META_KEY);
          if (this.invalidated) throw new Error('Account partition was invalidated');
          return { meta, snapshotAcknowledged, committedSourceSeq: meta.acknowledged_source_seq };
        },
        controls,
      );
      controls.assertCurrent?.();
      this.meta = clone(result.meta);
      return {
        snapshotAcknowledged: result.snapshotAcknowledged,
        committedSourceSeq: result.committedSourceSeq,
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
