import type { HistoryReadRequest, HistoryReadResult, ReadRequest, ReadResult } from 'local-authenticated-read-connector/browser-signing';
import type { HistoryError } from '../contracts/delivery.mts';
import type {
  CaptureStateReportRequest, HistoryAcquisition, HistoryCheckBeginRequest, HistoryCheckBeginResponse,
} from '../protocol/read-only-validation.mts';

export type HistoryStatus = HistoryError | 'operator_paused';
export type WakeTrigger = HistoryCheckBeginRequest['trigger'];

export interface ParameterWait {
  reason: string;
  needed_revision: string;
  next_attempt_at: number;
}

export type AcquisitionRead = (ReadRequest | HistoryReadRequest) & {
  reserveProof?: () => Promise<boolean>;
  reservedIdentity?: boolean;
};

export interface AcquisitionSigner {
  readonly paused?: boolean;
  pause?(): void;
  resume?(): void;
  blockedReason?(): Promise<HistoryStatus | null>;
  parameterOwner?: {
    scheduleWait(wait: ParameterWait, jobId: string): Promise<void>;
    clearWait(jobId: string): Promise<void>;
  } | null;
  prepare?(options: {
    signal: AbortSignal;
    parameterWait: ParameterWait | null;
    reserveProof: () => Promise<boolean>;
  }): Promise<boolean>;
  read(request: AcquisitionRead): Promise<ReadResult | HistoryReadResult>;
}

export interface AcquisitionConfig {
  creator_account_id: string;
  config_revision: string;
  history_acquisition?: HistoryAcquisition | null;
}

export interface AcquisitionSession {
  creator_account_id: string;
  applied_config_revision: string | null;
  connection_id?: string;
  fencing_token?: string;
  agent_stream_id?: string;
}

export type EnabledPolicy = HistoryAcquisition & {
  enabled: true;
  consent_revision: string;
  authorized_platform_creator_id: string;
};

export type CheckGrant = Extract<HistoryCheckBeginResponse, { result: 'granted' }>;
export type CaptureReport = Omit<CaptureStateReportRequest,
  'operation' | 'protocol_version' | 'auth_ticket' | 'agent_installation_id' | 'creator_account_id'>;
export type RequestCounters = CaptureReport['requests_since_last'];
export type DropCounters = CaptureReport['drops_since_last'];
type DropSource = DropCounters & { document: string };
export type CaptureState = Pick<CaptureReport, 'observing' | 'reason' | 'tabs' | 'page_socket_open'> & {
  runnable: boolean;
  drops?: DropCounters;
  drop_sources?: Record<string, DropSource>;
  drop_tabs?: number[];
};

interface LedgerDay {
  requests: RequestCounters;
  automatic: number;
  acked?: RequestCounters;
}

interface NonPageRow {
  cursor?: never;
  boundary?: never;
  lease_token?: never;
  committed_pages?: never;
}
interface NonCheckRow {
  check_id?: never;
}

// This row shares the history store but carries no page lease or cursor.
export interface CatchupControl extends NonPageRow, NonCheckRow {
  kind: 'catchup_control';
  job_id: 'catchup:control';
  schema_version: 1;
  account_epoch: number;
  days?: Record<string, LedgerDay>;
  minute?: number;
  used?: number;
  history_pending?: boolean;
  recovering?: boolean;
  recovery_not_before?: number;
  history_at?: number;
  rpc_not_before?: number;
  rpc_failures?: number;
  check_not_before?: number;
  begin_request_id?: string | null;
  was_runnable?: boolean;
  was_observing?: boolean;
  drop_total?: DropCounters;
  drop_seen?: DropCounters;
  drop_acked?: DropCounters;
  drop_worker?: string;
  drop_documents?: Record<string, DropSource>;
  report_worker?: string;
  report_signature?: string;
  report_seq?: number;
  pending_report?: CaptureReport | null;
  pending_totals?: { requests: RequestCounters; drops: DropCounters; signature: string } | null;
}

interface AuthorizedJob {
  job_id: string;
  account_epoch: number;
  creator_account_id: string;
  authorization_revision: string;
  authorized_platform_creator_id: string;
  parameter_wait?: ParameterWait | null;
}

export interface SigningDependencyJob extends AuthorizedJob, NonPageRow, NonCheckRow {
  kind: 'signing_dependency';
}

interface PageJob extends AuthorizedJob {
  generation_id: string;
  lease_token: string;
  cursor: string | null;
  boundary: 'history_start' | 'inventory_end' | null;
  committed_pages?: number;
}

interface GenerationJob extends PageJob, NonCheckRow {
  as_of: string;
  retry_count: number;
  next_attempt_at?: string | null;
  last_error_code?: string | null;
  last_validation_error?: string | null;
}

export interface InventoryJob extends GenerationJob {
  kind: 'inventory';
  phase: 'start' | 'inventory' | 'conversations' | 'closed' | 'failed';
  recent_window_days: number;
  lookup_exhausted?: boolean;
  /** Lists in a row before this one that closed without reaching their end. */
  unfinished_before?: number;
}

export interface ConversationJob extends GenerationJob {
  kind: 'conversation';
  phase: 'history' | 'complete' | 'failed';
  conversation_id: string;
  counterparty_id: string | null;
  earliest_observed_at: string | null;
  head_reconciled: boolean;
  required_heads?: string[];
  repair_since?: number | null;
  repair_head_at?: string | null;
  refused_version?: string | null;
  gone_only?: boolean;
  last_activity_at: string | null;
  recent_priority: boolean;
}

interface Head { message_id?: string; sent_at?: string }
export interface FrozenConversation {
  target: Head;
  cursor: string | null;
  seen_cursors: string[];
  counterparty_id?: string | null;
  probe: boolean;
}

export interface CatchupJob extends PageJob {
  job_id: 'catchup:active';
  kind: 'catchup';
  schema_version: 1;
  check_id: string;
  request_id: string;
  phase: 'inventory' | 'messages' | 'completed' | 'abandoned';
  seen_cursors: string[];
  seen: string[];
  queue: string[];
  frozen: Record<string, FrozenConversation>;
  coverage_generation_id?: string;
  changed: number;
  movers: number;
  omitted_chat_count?: number;
  omitted_deferred_count?: number;
  counts: { list: number; messages: number; probes: number };
  heads: { chat_id: string; head_message_id?: string; head_sent_at?: string }[];
  strategies: ('timestamp' | 'probe')[];
  final_source_seq: number;
  retries: number;
  B: number;
  grant: CheckGrant;
  gap_epoch: number;
  grant_used: number;
  renew_at: number;
  retry_at?: number | null;
  list_anchor?: string;
}

export type HistoryJob = InventoryJob | ConversationJob | CatchupJob | SigningDependencyJob | CatchupControl;
