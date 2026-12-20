import { AUTHORING_CAPABILITIES, AUTHORING_HELLO_CAPABILITIES } from '../protocol/authoring-capabilities.mts';
import { AgentConfigClient } from './agent-config-client.mts';
import { DurableIngestOutbox, type AuthoringRows } from './durable-outbox.mts';
import { createIndexedDbIngestionStorage } from './indexeddb-ingestion-storage.mts';
import { composeAgentRuntime, type RuntimeOptions } from './read-only-agent-runtime.mts';

export { AgentRuntime, createAccountSigningPersistence } from './agent-runtime-core.mts';

export function createAgentRuntime(options: RuntimeOptions<AuthoringRows>) {
  return composeAgentRuntime(options, {
    ingestionStorageFactory: settings => createIndexedDbIngestionStorage(undefined, settings),
    outboxFactory: settings => new DurableIngestOutbox(settings),
    configClientFactory: settings => new AgentConfigClient(settings),
    capabilities: AUTHORING_CAPABILITIES,
    helloCapabilities: AUTHORING_HELLO_CAPABILITIES,
  });
}
