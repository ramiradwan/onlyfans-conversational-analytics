import { READ_ONLY_CAPABILITIES, SESSION_CAPABILITIES } from '../contracts/capabilities.mts';
import { defineAgentHello } from '../contracts/hello.mts';

export const AUTHORING_CAPABILITIES = Object.freeze([
  ...READ_ONLY_CAPABILITIES,
  'command.message.send',
] as const);

export const AUTHORING_HELLO_CAPABILITIES = Object.freeze([
  ...AUTHORING_CAPABILITIES,
  ...SESSION_CAPABILITIES,
] as const);

export type AuthoringCapability = typeof AUTHORING_HELLO_CAPABILITIES[number];
export const AUTHORING_HELLO = defineAgentHello(AUTHORING_HELLO_CAPABILITIES);
