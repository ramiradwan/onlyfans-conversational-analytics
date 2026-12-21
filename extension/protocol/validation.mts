import { array, boolean, integer, literal, object } from './read-only-validation.mts';

export * from './read-only-validation.mts';

export const commandPolicy = object({
  allowed_actions: array(literal('message.send')),
  max_text_length: integer(1),
  require_idempotency: boolean,
});
