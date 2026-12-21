import { READ_ONLY_HELLO, READ_ONLY_HELLO_CAPABILITIES } from '../contracts/capabilities.mts';
import { array, boolean, integer, object } from './read-only-validation.mts';
import { agentPayloads, brainPayloads, configParser, direction, predicate } from './messages.mts';

export {
  parseAgentConfigGetRequest, isAgentConfigGetRequest,
  parseCaptureStateReportRequest, parseCaptureStateReportResponse,
  parseHistoryCheckBeginRequest, parseHistoryCheckBeginResponse,
} from './messages.mts';
export { ProtocolValidationError } from './read-only-validation.mts';
export { READ_ONLY_CAPABILITIES, READ_ONLY_HELLO_CAPABILITIES } from '../contracts/capabilities.mts';

const inactiveActionPolicy = object({
  allowed_actions: array<never>(() => {}, 0, 0),
  max_text_length: integer(1),
  require_idempotency: boolean,
});

export const parseAgentToBrainMessage = direction(agentPayloads(READ_ONLY_HELLO, READ_ONLY_HELLO_CAPABILITIES));
export const parseBrainToAgentMessage = direction(brainPayloads);
export const parseAgentConfigDocumentResponse = configParser(inactiveActionPolicy);
export const isAgentToBrainMessage = predicate(parseAgentToBrainMessage);
export const isBrainToAgentMessage = predicate(parseBrainToAgentMessage);
export const isAgentConfigDocumentResponse = predicate(parseAgentConfigDocumentResponse);

export type ReadOnlyAgentToBrainMessage = ReturnType<typeof parseAgentToBrainMessage>;
export type ReadOnlyBrainToAgentMessage = ReturnType<typeof parseBrainToAgentMessage>;
export type ReadOnlyAgentConfigDocumentResponse = ReturnType<typeof parseAgentConfigDocumentResponse>;
