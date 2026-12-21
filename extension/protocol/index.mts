import { AUTHORING_HELLO, AUTHORING_HELLO_CAPABILITIES } from './authoring-capabilities.mts';
import {
  boolean, commandPolicy, discriminated, isoDateTime, literal, nonEmptyString, nullable, object, string, uuid,
} from './validation.mts';
import { agentPayloads, brainPayloads, configParser, direction, predicate } from './messages.mts';

export {
  parseAgentConfigGetRequest, isAgentConfigGetRequest,
  parseCaptureStateReportRequest, parseCaptureStateReportResponse,
  parseHistoryCheckBeginRequest, parseHistoryCheckBeginResponse,
} from './messages.mts';
export { ProtocolValidationError } from './read-only-validation.mts';

const commandAction = discriminated({
  'message.send': object({
    type: literal('message.send'),
    conversation_id: nonEmptyString,
    text: nonEmptyString,
    media_url: nullable(string),
  }),
});
const commandOutput = object({ external_message_id: nullable(string) });
const commandError = object({
  code: literal('rejected', 'deadline_exceeded', 'platform_error', 'execution_error'),
  detail: nonEmptyString,
  retryable: boolean,
});

export const parseAgentToBrainMessage = direction({
  ...agentPayloads(AUTHORING_HELLO, AUTHORING_HELLO_CAPABILITIES),
  'command.result': object({
    connection_id: uuid,
    fencing_token: nonEmptyString,
    creator_account_id: nonEmptyString,
    command_id: uuid,
    result_id: uuid,
    status: literal('accepted', 'succeeded', 'failed'),
    completed_at: isoDateTime,
    output: nullable(commandOutput),
    error: nullable(commandError),
  }),
});

export const parseBrainToAgentMessage = direction({
  ...brainPayloads,
  'command.execute': object({
    connection_id: uuid,
    fencing_token: nonEmptyString,
    creator_account_id: nonEmptyString,
    command_id: uuid,
    deadline: isoDateTime,
    idempotency_policy: literal('deduplicate'),
    action: commandAction,
  }),
  'command.result.ack': object({
    connection_id: uuid,
    creator_account_id: nonEmptyString,
    command_id: uuid,
    result_id: uuid,
    recorded_at: isoDateTime,
  }),
});

export const parseAgentConfigDocumentResponse = configParser(commandPolicy);
export const isAgentToBrainMessage = predicate(parseAgentToBrainMessage);
export const isBrainToAgentMessage = predicate(parseBrainToAgentMessage);
export const isAgentConfigDocumentResponse = predicate(parseAgentConfigDocumentResponse);
