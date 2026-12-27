export const AGENT_HELLO = 'agent.hello';
const DELIVERY_CONTRACT = 'confirmed-baseline-v2';

interface HelloFields<Text, Capabilities, Sequence, Revision> {
  authTicket: Text;
  creatorAccountId: Text;
  capabilities: Capabilities;
  extensionVersion: Text;
  identity: {
    agentInstallationId: Text;
    agentStreamId: Text;
    lastAcknowledgedSourceSeq: Sequence;
    appliedConfigRevision: Revision;
  };
}

// Use the same keys and order for outbound values and the parser's required fields.
function payload<Text, Capabilities, Sequence, Revision, Contract>(
  fields: HelloFields<Text, Capabilities, Sequence, Revision>, deliveryContract: Contract,
) {
  return {
    auth_ticket: fields.authTicket,
    agent_installation_id: fields.identity.agentInstallationId,
    requested_creator_account_id: fields.creatorAccountId,
    capabilities: fields.capabilities,
    extension_version: fields.extensionVersion,
    agent_stream_id: fields.identity.agentStreamId,
    delivery_contract: deliveryContract,
    last_acknowledged_source_seq: fields.identity.lastAcknowledgedSourceSeq,
    applied_config_revision: fields.identity.appliedConfigRevision,
  };
}

type Check = (value: unknown, path: string) => void;
interface Validators {
  nonEmptyString: Check;
  uuid: Check;
  string: Check;
  integer: (minimum: number) => Check;
  literal: (...allowed: string[]) => Check;
  array: (check: Check, minimum: number) => Check;
  nullable: (check: Check) => Check;
}

export function agentHelloMessage<Capability extends string>(
  input: HelloFields<string, readonly Capability[], number, string | null> & { messageId: string },
) {
  return {
    type: AGENT_HELLO,
    protocol_version: '2',
    message_id: input.messageId,
    payload: payload(input, DELIVERY_CONTRACT),
  } as const;
}

export function defineAgentHello<Capability extends string>(allowed: readonly Capability[]) {
  const message = agentHelloMessage<Capability>;

  // Each parser supplies its own primitives so validation failures retain its error class.
  function requiredFields(check: Validators) {
    return payload({
      authTicket: check.nonEmptyString,
      creatorAccountId: check.nonEmptyString,
      capabilities: check.array(check.literal(...allowed), 1),
      extensionVersion: check.nonEmptyString,
      identity: {
        agentInstallationId: check.uuid,
        agentStreamId: check.uuid,
        lastAcknowledgedSourceSeq: check.integer(0),
        appliedConfigRevision: check.nullable(check.string),
      },
    }, check.literal(DELIVERY_CONTRACT));
  }

  return Object.freeze({ message, requiredFields });
}
