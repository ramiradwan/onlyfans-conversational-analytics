import { createAgentRuntime } from './transport/agent-runtime.mts';
import { AgentWebSocketClient } from './transport/agent-websocket.mts';
import { accountDatabaseName, expirePendingBodies } from './transport/indexeddb-ingestion-storage.mts';
import { startWorker } from './runtime/worker.mts';

export const {
  companionClient, chromeAdapter, signingParameterOwner, captureDiagnostics, agentRuntime, captureScope,
  controlQueue, provisioningIdentityBridge, captureIngestion, captureMessageBridge, previewMetrics,
  activationEvidenceStore, legalConsentAuthorization, legalActivationController,
  legalActivationAuditSnapshot, agentDiagnosticSnapshot, onboarding, browserAuth, browserTaskOwner,
  pairedBrowserTasks, desktopPort, consentController,
} = startWorker({
  createRuntime: createAgentRuntime,
  SocketClient: AgentWebSocketClient,
  accountDatabaseName,
  expirePendingBodies,
});
