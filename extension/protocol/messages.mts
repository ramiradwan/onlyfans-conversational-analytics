import { validDeltaSource } from './message-observation.mts';
import {
  ProtocolValidationError,
  captureStateReportRequest, captureStateReportResponse, historyCheckBeginRequest, historyCheckBeginResponse,
  array,
  boolean,
  capturePolicy,
  coverageEvidence,
  digest,
  discriminatedBy,
  historyAcquisition,
  integer,
  isoDateTime,
  literal,
  nonEmptyString,
  nullable,
  object,
  rawChat,
  deliveryChange,
  rawMessage,
  string,
  uuid,
  validated,
  type Validated,
  type Validator,
} from './read-only-validation.mts';

import { AGENT_HELLO, type defineAgentHello } from '../contracts/hello.mts';

const healthSummary = object({ status: literal('healthy', 'degraded'), detail: nullable(string) });
const snapshotIdentity = {
  connection_id: uuid,
  fencing_token: nonEmptyString,
  creator_account_id: nonEmptyString,
  agent_installation_id: uuid,
  snapshot_id: uuid,
  agent_stream_id: uuid,
};
const snapshotChatRecord = discriminatedBy('tombstone', {
  false: object({ tombstone: literal(false), chat: rawChat }),
  true: object({ tombstone: literal(true), chat_id: nonEmptyString }),
});
const snapshotMessageRecord = discriminatedBy('tombstone', {
  false: object({ tombstone: literal(false), message: rawMessage }),
  true: object({
    tombstone: literal(true),
    message_id: nonEmptyString,
    chat_id: nonEmptyString,
  }),
});
const recordValidators = {
  chat: snapshotChatRecord,
  message: snapshotMessageRecord,
  coverage_evidence: coverageEvidence,
};
const snapshotChunkBase = object({
  ...snapshotIdentity,
  frame_kind: literal('chunk'),
  chunk_index: integer(0),
  entity_kind: literal('chat', 'message', 'coverage_evidence'),
  records: array(() => {}, 1, 100),
});

type Records = typeof recordValidators;
type Chunk = Omit<Validated<typeof snapshotChunkBase>, 'records' | 'entity_kind'> & {
  [K in keyof Records]: { entity_kind: K; records: Validated<Records[K]>[] }
}[keyof Records];

function snapshotChunk(value: unknown, path: string): asserts value is Chunk {
  const chunk = validated(snapshotChunkBase, value, path);
  const check: Validator<unknown> = recordValidators[chunk.entity_kind];
  chunk.records.forEach((record, index) => {
    const recordPath = `${path}.records[${index}]`;
    check(record, recordPath);
    if (new TextEncoder().encode(JSON.stringify(record)).byteLength > 393_216) {
      throw new ProtocolValidationError(recordPath, 'normalized snapshot record exceeds 384 KiB');
    }
  });
}

const beginShape = object({
  ...snapshotIdentity,
  frame_kind: literal('begin'),
  through_seq: integer(0),
  chunk_count: integer(0),
  record_counts: object({
    chats: integer(0),
    messages: integer(0),
    coverage_evidence: integer(0),
  }),
  max_frame_bytes: literal(524_288),
}, {
  replaces_snapshot_id: uuid,
  discard_coverage_through_seq: integer(0),
});
function snapshotBegin(value: unknown, path: string): asserts value is Validated<typeof beginShape> {
  const begin = validated(beginShape, value, path);
  if (begin.replaces_snapshot_id === begin.snapshot_id) {
    throw new ProtocolValidationError(path, 'replacement requires a new snapshot ID');
  }
  const cutoff = begin.discard_coverage_through_seq;
  if (cutoff !== undefined && (cutoff < begin.through_seq || begin.record_counts.coverage_evidence !== 0)) {
    throw new ProtocolValidationError(path, 'invalid coverage cutoff for repair');
  }
}
const snapshotFrame = discriminatedBy('frame_kind', {
  begin: snapshotBegin,
  chunk: snapshotChunk,
  commit: object({
    ...snapshotIdentity,
    frame_kind: literal('commit'),
    chunk_count: integer(0),
  }),
});

const deltaShape = object({
  connection_id: uuid,
  fencing_token: nonEmptyString,
  creator_account_id: nonEmptyString,
  agent_installation_id: uuid,
  event_id: uuid,
  agent_stream_id: uuid,
  source_seq: integer(1),
  acquisition_origin: literal('passive', 'signer'),
  change: deliveryChange,
}, {check_id: nullable(uuid)});
function delta(value: unknown, path: string): asserts value is Validated<typeof deltaShape> {
  const payload = validated(deltaShape, value, path);
  if (payload.change.type === 'delivery.gap'
    && ('check_id' in payload || payload.change.discard_coverage_through_seq < payload.source_seq)) {
    throw new ProtocolValidationError(path, 'invalid gap in delivery');
  }
  if (!validDeltaSource(payload)) {
    throw new ProtocolValidationError(`${path}.acquisition_origin`, 'message observation source differs');
  }
}

export function agentPayloads<C extends string>(
  hello: ReturnType<typeof defineAgentHello<C>>, capabilities: readonly C[],
) {
  const helloFields = object(hello.requiredFields({
    nonEmptyString, uuid, string, integer, literal, array, nullable,
  }));
  function handshake(value: unknown, path: string): asserts value is ReturnType<typeof hello.message>['payload'] {
    validated(helloFields, value, path);
  }
  const capabilityStatus = object({
    capability: literal(...capabilities),
    status: literal('active', 'degraded', 'unsupported'),
    detail: nullable(string),
  });
  return {
    [AGENT_HELLO]: handshake,
    'ingest.delta': delta,
    'agent.heartbeat': object({
      connection_id: uuid,
      fencing_token: nonEmptyString,
      creator_account_id: nonEmptyString,
      applied_config_revision: nullable(string),
      health: healthSummary,
    }),
    'ingest.snapshot': snapshotFrame,
    'presence.observed': object({
      connection_id: uuid,
      fencing_token: nonEmptyString,
      creator_account_id: nonEmptyString,
      observation_id: integer(0),
      observed_at: isoDateTime,
      online_platform_user_ids: array(nonEmptyString),
    }),
    'config.applied': object({
      connection_id: uuid,
      fencing_token: nonEmptyString,
      creator_account_id: nonEmptyString,
      config_revision: nonEmptyString,
      digest,
      outcome: literal('applied', 'degraded', 'rejected'),
      capabilities: array(capabilityStatus, 1),
    }),
  };
}

export const brainPayloads = {
  'agent.session': object({
    connection_id: uuid,
    fencing_token: nonEmptyString,
    creator_account_id: nonEmptyString,
    agent_installation_id: uuid,
    agent_stream_id: uuid,
    committed_source_seq: integer(0),
    resume_action: literal('resume', 'snapshot_required'),
    required_config_revision: nonEmptyString,
    reconnect_auth_ticket: nonEmptyString,
    config_auth_ticket: nonEmptyString,
    pending_snapshot_id: nullable(uuid),
    next_expected_chunk_index: integer(0),
    lease: object({ heartbeat_interval_seconds: integer(1, 300), lease_timeout_seconds: integer(1, 900) }),
  }),
  'sync.required': object({
    connection_id: uuid,
    creator_account_id: nonEmptyString,
    reason: literal('unknown_stream', 'missing_checkpoint', 'sequence_gap', 'local_reset', 'invariant_failed'),
    expected_agent_stream_id: nullable(uuid),
    expected_next_source_seq: integer(0),
    pending_snapshot_id: nullable(uuid),
    next_expected_chunk_index: integer(0),
    snapshot: object({
      include_chats: literal(true),
      include_messages: literal(true),
      include_coverage_evidence: literal(false),
      max_frame_bytes: literal(524_288),
      max_records_per_chunk: literal(100),
    }),
  }),
  'ingest.ack': object({
    connection_id: uuid,
    creator_account_id: nonEmptyString,
    agent_stream_id: uuid,
    snapshot_id: nullable(uuid),
    committed_source_seq: integer(0),
    snapshot_progress: nullable(object({
      snapshot_id: uuid,
      next_expected_chunk_index: integer(0),
      committed: boolean,
    })),
  }),
  'ingest.rejected': object({
    connection_id: uuid,
    creator_account_id: nonEmptyString,
    rejected_message_id: uuid,
    event_id: nullable(uuid),
    code: literal(
      'invalid_payload',
      'identity_conflict',
      'stale_fence',
      'sequence_gap',
      'invariant_failed',
      'chunk_conflict',
      'snapshot_incomplete',
      'frame_too_large',
    ),
    retryable: boolean,
    detail: nonEmptyString,
  }),
  'protocol.error': object({
    code: literal('unsupported_version', 'wrong_role', 'pre_handshake', 'identity_conflict', 'validation_failed', 'unauthorized', 'internal_error'),
    related_message_id: nullable(uuid),
    retryable: boolean,
    fatal: boolean,
    detail: nonEmptyString,
  }),
  'config.available': object({
    connection_id: uuid,
    creator_account_id: nonEmptyString,
    required_config_revision: nonEmptyString,
    digest,
  }),
};

export type Envelope<T extends string, P> = {
  type: T;
  protocol_version: '2';
  message_id: string;
  correlation_id?: string | null;
  payload: P;
};

type Payloads = Record<string, Validator<unknown>>;
type Message<P extends Payloads> = {
  [K in keyof P & string]: Envelope<K, Validated<P[K]>>
}[keyof P & string];

// Membership and payload checks come from one directional table. Each entry
// accepts only its own closed envelope and its own payload.
export function direction<P extends Payloads>(payloads: P) {
  function check(value: unknown, path: string): asserts value is Message<P> {
    if (typeof value !== 'object' || value === null || Array.isArray(value)) {
      throw new ProtocolValidationError(path, 'expected object');
    }
    const type = 'type' in value ? value.type : undefined;
    const payload = typeof type === 'string' && Object.hasOwn(payloads, type) ? payloads[type] : undefined;
    if (typeof type !== 'string' || !payload) {
      throw new ProtocolValidationError(`${path}.type`, 'message is not allowed in this direction');
    }
    validated(object(
      { type: literal(type), protocol_version: literal('2'), message_id: uuid, payload },
      { correlation_id: nullable(uuid) },
    ), value, path);
    if (type === 'ingest.snapshot' && new TextEncoder().encode(JSON.stringify(value)).byteLength > 524_288) {
      throw new ProtocolValidationError(path, 'snapshot frame exceeds 512 KiB');
    }
  }
  return (value: unknown) => validated(check, value);
}

export function predicate<T>(parse: (value: unknown) => T) {
  return (value: unknown): value is T => {
    try {
      parse(value);
      return true;
    } catch (error) {
      if (error instanceof ProtocolValidationError) return false;
      throw error;
    }
  };
}

const configGetRequest = object({
  operation: literal('agent.config.get'),
  protocol_version: literal('2'),
  auth_ticket: nonEmptyString,
  agent_installation_id: uuid,
  creator_account_id: nonEmptyString,
  current_etag: nullable(string),
  current_config_revision: nullable(string),
  supported_config_schema_versions: array(literal('2'), 1),
});

export function configParser<T>(policy: Validator<T>) {
  const configDocumentResponse = object({
    operation: literal('agent.config.document'),
    protocol_version: literal('2'),
    creator_account_id: nonEmptyString,
    config_revision: nonEmptyString,
    config_schema_version: literal('2'),
    digest,
    etag: nonEmptyString,
    issued_at: isoDateTime,
    capture_policy: capturePolicy,
    command_policy: policy,
    history_acquisition: historyAcquisition,
  });
  return (value: unknown) => validated(configDocumentResponse, value);
}

export const parseAgentConfigGetRequest = (value: unknown) => validated(configGetRequest, value);
export const isAgentConfigGetRequest = predicate(parseAgentConfigGetRequest);
export const parseCaptureStateReportRequest = (value: unknown) => validated(captureStateReportRequest, value);
export const parseCaptureStateReportResponse = (value: unknown) => validated(captureStateReportResponse, value);
export const parseHistoryCheckBeginRequest = (value: unknown) => validated(historyCheckBeginRequest, value);
export const parseHistoryCheckBeginResponse = (value: unknown) => validated(historyCheckBeginResponse, value);
