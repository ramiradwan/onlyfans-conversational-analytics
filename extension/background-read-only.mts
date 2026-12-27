import { createReadOnlyAgentRuntime } from './transport/read-only-agent-runtime.mts';
import { ReadOnlyAgentWebSocketClient } from './transport/read-only-agent-websocket.mts';
import { createProvisioningCompanionGuard } from './runtime/provisioning-companion-guard.mts';
import { accountDatabaseName, expirePendingBodies } from './transport/read-only-indexeddb-ingestion-storage.mts';
import { startWorker } from './runtime/worker.mts';

export const {
  companionClient, chromeAdapter, signingParameterOwner, captureDiagnostics, agentRuntime, captureScope,
  controlQueue, provisioningIdentityBridge, captureIngestion, captureMessageBridge, previewMetrics,
  activationEvidenceStore, legalConsentAuthorization, legalActivationController,
  legalActivationAuditSnapshot, agentDiagnosticSnapshot, onboarding, browserAuth, browserTaskOwner,
  pairedBrowserTasks, desktopPort, consentController, provisioningCompanionGuard,
} = startWorker({
  createRuntime: createReadOnlyAgentRuntime,
  SocketClient: ReadOnlyAgentWebSocketClient,
  accountDatabaseName,
  expirePendingBodies,
  provisioningGuard: createProvisioningCompanionGuard,
});
