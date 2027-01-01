import type { CoverageEvidence, RawChat, RawIngestChange } from '../protocol/read-only-validation.mts';
import type { MessageObservation } from '../protocol/message-observation.mts';
import type {
  AgentConfigDocumentResponse, IngestAckPayload, IngestDeltaPayload, SnapshotChatRecord,
} from '../protocol/types.mts';
import type { ConversationJob, HistoryJob } from './acquisition-types.mts';

export interface TransactionGuard {
  signal?: AbortSignal | null;
  assertCurrent?: (() => void) | null;
}

export interface DeliveryEnvelope {
  delivery_id: string;
  created_at_ms: number;
}

export interface DeliveryInput {
  delivery: DeliveryEnvelope;
  change: RawIngestChange;
  parentChange?: RawIngestChange | null;
  payloadDigest: string;
  now?: () => number;
}

export interface DeliveryResult {
  ok: true;
  delivery_id: string;
  accepted: true;
  source_seq: number | null;
  material_transition: boolean;
}

export type OutboxItem = Pick<IngestDeltaPayload,
  'event_id' | 'source_seq' | 'acquisition_origin' | 'check_id' | 'change'> & { expires_at?: number };
export type StoredOutboxItem = Omit<OutboxItem, 'change'> & {
  change: Exclude<OutboxItem['change'], { type: 'message.upsert' }>
    | { type: 'message.pending'; message_id: string; chat_id: string };
};
export type Origin = OutboxItem['acquisition_origin'];
export type SnapshotProgress = NonNullable<IngestAckPayload['snapshot_progress']>;
export type EntityKind = 'chat' | 'message' | 'coverage_evidence';
export type ChatMaterial = (RawChat & { tombstone?: false }) | { tombstone: true; chat_id: string };
export interface MessageReceipt {
  message_id: string;
  chat_id: string;
  immutable_mac: string;
  wording_mac: string;
  evidence_since_seq?: number;
  missing?: true;
  oversized_bytes?: number;
  event_kind_mac: string | null;
  observation?: MessageObservation;
  tombstone?: never;
}
export type MessageTombstone = { tombstone: true; message_id: string; chat_id: string };
export type MessageMaterial = MessageReceipt | MessageTombstone;
export type CoverageMaterial = { evidence_key: string; evidence: CoverageEvidence };
export type Material = ChatMaterial | MessageMaterial | CoverageMaterial;
export type EntityEnvelope<T extends Material = Material> = T & { last_source_seq: number; last_origin: Origin };

type EntityCounts = { chats: number; messages: number; coverage_evidence: number };
interface SnapshotState {
  snapshot_id: string;
  through_seq: number;
  discard_coverage_through_seq?: number;
  rollback_checkpoint?: number;
  state: 'building' | 'ready';
}

export interface SnapshotManifest extends SnapshotState {
  scan_kind_index: number;
  scan_after_key: string | null;
  next_chunk_index: number;
  chunk_count: number | null;
  record_counts: EntityCounts;
}

export type SnapshotRecord = SnapshotChatRecord | MessageTombstone;
export interface SnapshotChunk {
  key: string;
  snapshot_id: string;
  chunk_index: number;
  entity_kind: 'chat' | 'message';
  records: SnapshotRecord[];
}

export interface IngestionMeta {
  version: 3;
  creator_account_id: string;
  agent_stream_id: string;
  account_epoch: number;
  last_source_seq: number;
  acknowledged_source_seq: number;
  recovery_floor_seq: number;
  applied_config_revision: string | null;
  outbox_count: number;
  pending_message_count: number;
  pending_expires_at: number | null;
  missing_message_count: number;
  discard_coverage_through_seq: number;
  deletion_revision: number;
  entity_counts: EntityCounts;
  pending_snapshot: (SnapshotState & { next_expected_chunk_index: number }) | null;
}

export type ValidateAuthorization = () => unknown;
export interface CommitPageOptions extends TransactionGuard {
  jobId: string;
  expectedAccountEpoch: number;
  expectedLeaseToken: string | null;
  changes?: RawIngestChange[];
  evidence?: (CoverageEvidence | ((sequence: number, job: HistoryJob) => CoverageEvidence))[];
  nextCursor?: HistoryJob['cursor'] | null;
  boundary?: HistoryJob['boundary'] | null;
  jobPatch?: Partial<HistoryJob>;
  spawnJobs?: HistoryJob[];
  repair?: { conversation: ConversationJob; since: number };
  checkId?: string | null;
  validateAuthorization?: ValidateAuthorization | null;
}

// Logical rows after decryption. Keep store-specific records visible to all transaction callers.
export interface IngestionRows {
  meta: IngestionMeta;
  pending_bodies: {
    source_seq: number;
    expires_at: number;
    message_id: string;
    chat_id: string;
    change: Extract<RawIngestChange, { type: 'message.upsert' }>;
  };
  outbox: StoredOutboxItem;
  chats: EntityEnvelope<ChatMaterial>;
  confirmed_chats: ChatMaterial;
  recovery_gaps: { chat_id: string; missing_count: number; refused_version?: string };
  messages: EntityEnvelope<MessageMaterial>;
  coverage_evidence: EntityEnvelope<CoverageMaterial>;
  history_jobs: HistoryJob;
  config: { key: 'active'; document: AgentConfigDocumentResponse };
  delivery_receipts: {
    delivery_id: string;
    schema: 'ofca-delivery-receipt/v1';
    payload_digest: string;
    expires_at: number;
    result: DeliveryResult;
  };
  snapshot_manifests: SnapshotManifest;
  snapshot_chunks: SnapshotChunk;
  credentials:
    | { key: 'signer-state'; creator_account_id: string; state: object }
    | { key: 'signer-refresh-budget'; browserSession?: string; creator_account_id: string; attempts: number[] };
}

export type StoreName<Rows> = keyof Rows & string;
export type PrimaryKey<Store> = Store extends 'outbox' | 'pending_bodies' ? number : string;
export type IndexNames = {
  messages: 'chat_id';
  coverage_evidence: 'last_source_seq';
  delivery_receipts: 'expires_at';
  pending_bodies: 'expires_at' | 'chat_id' | 'message_id';
};
export type IndexKey<Store> = Store extends 'messages' ? string : Store extends 'pending_bodies' ? number | string : number;
type PageRow<Rows, S extends keyof Rows> = { key: PrimaryKey<S>; value: Rows[S] };

export interface IngestionTransaction<Rows extends IngestionRows = IngestionRows> {
  wasSwept(sourceSeq: number, expiresAt: number): Promise<boolean>;
  messageComparison(messageId: string, field: 'immutable' | 'wording' | 'event_kind', value: unknown): Promise<string>;
  get<S extends StoreName<Rows>>(store: S, key: PrimaryKey<S>): Promise<Rows[S] | undefined>;
  getAll<S extends StoreName<Rows>>(store: S): Promise<Rows[S][]>;
  getAllKeys<S extends StoreName<Rows>>(store: S): Promise<PrimaryKey<S>[]>;
  getAllKeysFromIndex<S extends keyof IndexNames>(
    store: S, index: IndexNames[S], key: IndexKey<S>, limit?: number,
  ): Promise<PrimaryKey<S>[]>;
  getPage<S extends StoreName<Rows>>(
    store: S, options?: { afterKey?: PrimaryKey<S> | null; limit?: number },
  ): Promise<PageRow<Rows, S>[]>;
  getPageFromIndex<S extends keyof IndexNames>(
    store: S, index: IndexNames[S], options?: { afterIndexKey?: IndexKey<S> | null; limit?: number },
  ): Promise<(PageRow<Rows, S> & { indexKey: IndexKey<S> })[]>;
  put<S extends StoreName<Rows>>(store: S, value: Rows[S], key?: PrimaryKey<S>): Promise<PrimaryKey<S>>;
  delete<S extends StoreName<Rows>>(store: S, key: PrimaryKey<S>): Promise<void>;
  clear(store: StoreName<Rows>): Promise<void>;
}

export interface IngestionStorage<Rows extends IngestionRows = IngestionRows> {
  runTransaction<T>(
    mode: 'readonly' | 'readwrite',
    storeNames: StoreName<Rows>[],
    work: (transaction: IngestionTransaction<Rows>) => Promise<T>,
    guard?: TransactionGuard,
  ): Promise<T>;
}
