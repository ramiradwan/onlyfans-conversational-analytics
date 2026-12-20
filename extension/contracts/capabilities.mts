import { defineAgentHello } from './hello.mts';

// Configuration reports only the capture features that can be activated.
export const READ_ONLY_CAPABILITIES = Object.freeze([
  'capture.chats',
  'capture.messages',
  'capture.presence',
  'history.sync',
] as const);

// The initial handshake also advertises services available to this session.
export const SIGNING_PARAMETER_CAPABILITY = 'signing.parameters.v1';
export const SESSION_CAPABILITIES = Object.freeze([
  'history.catchup.v1',
  SIGNING_PARAMETER_CAPABILITY,
] as const);

export const READ_ONLY_HELLO_CAPABILITIES = Object.freeze([
  ...READ_ONLY_CAPABILITIES,
  ...SESSION_CAPABILITIES,
] as const);

export type ReadOnlyCapability = typeof READ_ONLY_HELLO_CAPABILITIES[number];
export const READ_ONLY_HELLO = defineAgentHello(READ_ONLY_HELLO_CAPABILITIES);
