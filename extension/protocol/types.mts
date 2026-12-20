// Wire types follow the validators. The local variant accepts every read-only
// payload and adds authoring messages. Consumers import only types from here.
import type {
  parseAgentConfigDocumentResponse, parseAgentConfigGetRequest, parseAgentToBrainMessage, parseBrainToAgentMessage,
} from './index.mts';
import type { CoverageEvidence, CaptureStateReportRequest } from './read-only-validation.mts';

export type { MessageObservation, ObservationState } from './message-observation.mts';
export type { Envelope } from './messages.mts';
export type {
  CapturePolicy, CaptureRule, CaptureStateReportRequest, CaptureStateReportResponse, CheckCounts, CheckHead,
  CoverageEvidence, HistoryAcquisition, HistoryCheckBeginRequest, HistoryCheckBeginResponse, RawChat,
  RawIngestChange, RawMessage,
} from './read-only-validation.mts';

export type AgentConfigGetRequest = ReturnType<typeof parseAgentConfigGetRequest>;
export type AgentConfigDocumentResponse = ReturnType<typeof parseAgentConfigDocumentResponse>;
export type AgentToBrainMessage = ReturnType<typeof parseAgentToBrainMessage>;
export type BrainToAgentMessage = ReturnType<typeof parseBrainToAgentMessage>;

export type AgentHelloMessage = Extract<AgentToBrainMessage, { type: 'agent.hello' }>;
export type AgentSessionMessage = Extract<BrainToAgentMessage, { type: 'agent.session' }>;
export type AgentHeartbeatMessage = Extract<AgentToBrainMessage, { type: 'agent.heartbeat' }>;
export type SyncRequiredMessage = Extract<BrainToAgentMessage, { type: 'sync.required' }>;
export type IngestSnapshotMessage = Extract<AgentToBrainMessage, { type: 'ingest.snapshot' }>;
export type IngestDeltaMessage = Extract<AgentToBrainMessage, { type: 'ingest.delta' }>;
export type IngestAckMessage = Extract<BrainToAgentMessage, { type: 'ingest.ack' }>;
export type IngestRejectedMessage = Extract<BrainToAgentMessage, { type: 'ingest.rejected' }>;
export type PresenceObservedMessage = Extract<AgentToBrainMessage, { type: 'presence.observed' }>;
export type ProtocolErrorMessage = Extract<BrainToAgentMessage, { type: 'protocol.error' }>;
export type ConfigAvailableMessage = Extract<BrainToAgentMessage, { type: 'config.available' }>;
export type ConfigAppliedMessage = Extract<AgentToBrainMessage, { type: 'config.applied' }>;
export type CommandExecuteMessage = Extract<BrainToAgentMessage, { type: 'command.execute' }>;
export type CommandResultMessage = Extract<AgentToBrainMessage, { type: 'command.result' }>;
export type CommandResultAckMessage = Extract<BrainToAgentMessage, { type: 'command.result.ack' }>;

export type AgentHelloPayload = AgentHelloMessage['payload'];
export type AgentSessionPayload = AgentSessionMessage['payload'];
export type AgentHeartbeatPayload = AgentHeartbeatMessage['payload'];
export type SyncRequiredPayload = SyncRequiredMessage['payload'];
export type IngestSnapshotPayload = IngestSnapshotMessage['payload'];
export type IngestDeltaPayload = IngestDeltaMessage['payload'];
export type IngestAckPayload = IngestAckMessage['payload'];
export type IngestRejectedPayload = IngestRejectedMessage['payload'];
export type PresenceObservedPayload = PresenceObservedMessage['payload'];
export type ProtocolErrorPayload = ProtocolErrorMessage['payload'];
export type ConfigAvailablePayload = ConfigAvailableMessage['payload'];
export type ConfigAppliedPayload = ConfigAppliedMessage['payload'];
export type CommandExecutePayload = CommandExecuteMessage['payload'];
export type CommandResultPayload = CommandResultMessage['payload'];
export type CommandResultAckPayload = CommandResultAckMessage['payload'];

export type CapabilityStatus = ConfigAppliedPayload['capabilities'][number];
export type HealthSummary = AgentHeartbeatPayload['health'];
export type CommandAction = CommandExecutePayload['action'];
export type CommandError = NonNullable<CommandResultPayload['error']>;
export type CommandOutput = NonNullable<CommandResultPayload['output']>;
export type CommandPolicy = AgentConfigDocumentResponse['command_policy'];
export type CheckEvidence = Extract<CoverageEvidence, { type: `check.${string}` }>;
export type CatchupRequest = Pick<CaptureStateReportRequest,
  'protocol_version' | 'auth_ticket' | 'agent_installation_id' | 'creator_account_id'>;
export type SnapshotChatRecord = Extract<IngestSnapshotPayload, { entity_kind: 'chat' }>['records'][number];
export type SnapshotMessageRecord = Extract<IngestSnapshotPayload, { entity_kind: 'message' }>['records'][number];
