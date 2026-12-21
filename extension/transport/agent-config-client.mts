import { AUTHORING_CAPABILITIES } from '../protocol/authoring-capabilities.mts';
import { parseAgentConfigDocumentResponse } from '../protocol/index.mts';
import {
  ConfigActivationError, ReadOnlyAgentConfigClient, type ConfigOptions, type ConfigPolicy,
} from './read-only-agent-config-client.mts';

export { AtomicConfigActivator, calculateConfigDigest, ConfigActivationError } from './read-only-agent-config-client.mts';

const localPolicy: ConfigPolicy = {
  parse: parseAgentConfigDocumentResponse,
  checkFeatures(document, capabilities) {
    if (document.command_policy.allowed_actions.includes('message.send')
      && !capabilities.includes('command.message.send')) {
      throw new ConfigActivationError(
        'unsupported_capability',
        'Configuration requires unsupported capability command.message.send',
      );
    }
  },
};

export class AgentConfigClient extends ReadOnlyAgentConfigClient {
  constructor(options: ConfigOptions) {
    super({ ...options, capabilities: options.capabilities ?? AUTHORING_CAPABILITIES }, localPolicy);
  }
}
