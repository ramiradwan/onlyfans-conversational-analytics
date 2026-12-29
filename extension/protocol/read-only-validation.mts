import { isMessageObservation, type MessageObservation } from './message-observation.mts';

export class ProtocolValidationError extends Error {
  constructor(path: string, message: string) {
    super(`${path}: ${message}`);
    this.name = 'ProtocolValidationError';
  }
}

// Both wire variants derive their types from these checks. A successful parse
// returns the original object, preserving its optional fields and key order.
export type Validator<T> = (value: unknown, path: string) => asserts value is T;
export type Validated<V> = V extends Validator<infer T> ? T : never;
type Fields = Record<string, Validator<unknown>>;
type Shape<R extends Fields, O extends Fields> =
  { [K in keyof R]: Validated<R[K]> } & { [K in keyof O]?: Validated<O[K]> };

export function validated<T>(validate: Validator<T>, value: unknown, path = '$'): T {
  validate(value, path);
  return value;
}

function record(value: unknown, path: string): asserts value is Record<string, unknown> {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) {
    throw new ProtocolValidationError(path, 'expected object');
  }
}

export function object<R extends Fields, O extends Fields = Record<never, never>>(
  required: R, optional?: O,
): Validator<Shape<R, O>> {
  const requiredFields = Object.entries(required);
  const optionalFields = optional ? Object.entries(optional) : [];
  const allowed = new Set([...Object.keys(required), ...Object.keys(optional ?? {})]);
  return (value, path) => {
    record(value, path);
    for (const key of Object.keys(value)) {
      if (!allowed.has(key)) throw new ProtocolValidationError(`${path}.${key}`, 'unknown field');
    }
    for (const [key, validate] of requiredFields) {
      if (!Object.hasOwn(value, key)) {
        throw new ProtocolValidationError(`${path}.${key}`, 'missing required field');
      }
      validated(validate, value[key], `${path}.${key}`);
    }
    for (const [key, validate] of optionalFields) {
      if (Object.hasOwn(value, key)) validated(validate, value[key], `${path}.${key}`);
    }
  };
}

export const nonEmptyString: Validator<string> = (value, path) => {
  if (typeof value !== 'string' || value.length === 0) {
    throw new ProtocolValidationError(path, 'expected non-empty string');
  }
};

export const string: Validator<string> = (value, path) => {
  if (typeof value !== 'string') throw new ProtocolValidationError(path, 'expected string');
};

export const boolean: Validator<boolean> = (value, path) => {
  if (typeof value !== 'boolean') throw new ProtocolValidationError(path, 'expected boolean');
};

export function integer(minimum = Number.MIN_SAFE_INTEGER, maximum = Number.MAX_SAFE_INTEGER): Validator<number> {
  return (value, path) => {
    if (typeof value !== 'number' || !Number.isSafeInteger(value) || value < minimum || value > maximum) {
      throw new ProtocolValidationError(path, `expected integer from ${minimum} through ${maximum}`);
    }
  };
}

export function literal<const T extends string | number | boolean>(...allowed: T[]): Validator<T> {
  return (value, path) => {
    if (!allowed.some(item => item === value)) {
      throw new ProtocolValidationError(path, `expected one of ${allowed.join(', ')}`);
    }
  };
}

export function nullable<T>(validator: Validator<T>): Validator<T | null> {
  return (value, path) => {
    if (value !== null) validator(value, path);
  };
}

export function array<T>(validator: Validator<T>, minimumLength = 0, maximumLength = Number.MAX_SAFE_INTEGER): Validator<T[]> {
  return (value, path) => {
    if (
      !Array.isArray(value)
      || value.length < minimumLength
      || value.length > maximumLength
    ) {
      throw new ProtocolValidationError(
        path,
        `expected array with ${minimumLength} through ${maximumLength} item(s)`,
      );
    }
    value.forEach((item: unknown, index) => validator(item, `${path}[${index}]`));
  };
}

export const uuid: Validator<string> = (value, path) => {
  if (typeof value !== 'string' || !/^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(value)) {
    throw new ProtocolValidationError(path, 'expected UUID');
  }
};

export const isoDateTime: Validator<string> = (value, path) => {
  if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/.test(value) || Number.isNaN(Date.parse(value))) {
    throw new ProtocolValidationError(path, 'expected ISO 8601 datetime with timezone');
  }
};

export const digest: Validator<string> = (value, path) => {
  if (typeof value !== 'string' || !/^sha256:[0-9a-f]{64}$/.test(value)) {
    throw new ProtocolValidationError(path, 'expected sha256 digest');
  }
};

export function discriminated<V extends Fields>(variants: V): Validator<Validated<V[keyof V]>> {
  return discriminatedBy('type', variants);
}

export function discriminatedBy<V extends Fields>(
  discriminator: string, variants: V,
): Validator<Validated<V[keyof V]>> {
  return (value, path) => {
    record(value, path);
    const key = value[discriminator];
    const variant = String(key);
    const validate = variants[variant];
    if ((discriminator === 'type' && typeof key !== 'string') || !Object.hasOwn(variants, variant) || !validate) {
      throw new ProtocolValidationError(`${path}.${discriminator}`, 'unknown discriminator');
    }
    validated(validate, value, path);
  };
}

const fullChat = object({
  chat_id: nonEmptyString,
  record_kind: literal('full'),
  platform_user_id: nonEmptyString,
  display_name: nullable(string),
  updated_at: isoDateTime,
});

const placeholderChat = object({
  chat_id: nonEmptyString,
  record_kind: literal('placeholder'),
  platform_user_id: nullable(nonEmptyString),
  display_name: nullable(string),
  updated_at: nullable(isoDateTime),
});

export const rawChat = discriminatedBy('record_kind', {
  full: fullChat,
  placeholder: placeholderChat,
});

export interface HistoryEventKind extends Record<string, unknown> {
  context: Record<string, unknown> & { account_id: string; conversation_id: string };
}

function historyEventKind(value: unknown, path: string): asserts value is HistoryEventKind {
  record(value, path);
  record(value.context, `${path}.context`);
  nonEmptyString(value.context.account_id, `${path}.context.account_id`);
  nonEmptyString(value.context.conversation_id, `${path}.context.conversation_id`);
  if (new TextEncoder().encode(JSON.stringify(value)).byteLength > 16384) {
    throw new ProtocolValidationError(path, 'history kind exceeds its bound');
  }
}

const rawMessageFields = object({
  message_id: nonEmptyString,
  chat_id: nonEmptyString,
  sender_platform_user_id: nonEmptyString,
  text: string,
  sent_at: isoDateTime,
  direction: literal('inbound', 'outbound'),
}, { observation: record, event_kind: nullable(historyEventKind) });

export type RawMessage = Omit<Validated<typeof rawMessageFields>, 'observation'> & { observation?: MessageObservation };

export function rawMessage(value: unknown, path: string): asserts value is RawMessage {
  const message = validated(rawMessageFields, value, path);
  if (Object.hasOwn(message, 'observation') && !isMessageObservation(message.observation, message.message_id)) {
    throw new ProtocolValidationError(`${path}.observation`, 'invalid message observation');
  }
  if (message.event_kind != null && message.event_kind.context.conversation_id !== message.chat_id) {
    throw new ProtocolValidationError(path, 'history kind conversation differs');
  }
}

const checkCounts = object({list: integer(0), messages: integer(0), probes: integer(0)});
const checkHead = object({chat_id: nonEmptyString}, {head_message_id: nullable(nonEmptyString), head_sent_at: nullable(isoDateTime)});
const headShape = object({
  type: literal('conversation.head_reconciled'), generation_id: uuid, conversation_id: nonEmptyString,
  reconciled_through: nullable(isoDateTime),
}, { unread_reason: literal('refused', 'gone') });
const reconciledHead: Validator<Validated<typeof headShape>> = (value, path) => {
  const head = validated(headShape, value, path);
  if (head.reconciled_through !== null && head.unread_reason !== undefined) {
    throw new ProtocolValidationError(path, 'a reconciled conversation cannot be unreadable');
  }
};

const inventoryShape = object({
  type: literal('check.inventory_closed'), generation_id: uuid,
  strategy: literal('timestamp', 'probe', 'mixed'), scanned: integer(0), changed: integer(0), movers: integer(0),
}, { omitted_chat_count: integer(0), omitted_deferred_count: integer(0) });
const closedInventory: Validator<Validated<typeof inventoryShape>> = (value, path) => {
  const inventory = validated(inventoryShape, value, path);
  if (inventory.omitted_deferred_count !== undefined
    && (inventory.omitted_chat_count === undefined || inventory.omitted_deferred_count > inventory.omitted_chat_count)) {
    throw new ProtocolValidationError(path, 'deferred conversations must be included in the omitted count');
  }
};

export const coverageEvidence = discriminated({
  'check.chat_reconciled': object({
    type: literal('check.chat_reconciled'), generation_id: uuid, chat_id: nonEmptyString,
    target_head: object({}, {message_id: nullable(nonEmptyString), sent_at: nullable(isoDateTime)}),
    reached: literal('boundary', 'history_start'), final_source_seq: integer(0),
  }),
  'check.inventory_closed': closedInventory,
  'check.completed': discriminatedBy('kind', {
    catch_up: object({type: literal('check.completed'), generation_id: uuid, kind: literal('catch_up'),
      final_source_seq: integer(0), pages_read: integer(0), counts: checkCounts}),
    canary: object({type: literal('check.completed'), generation_id: uuid, kind: literal('canary'),
      final_source_seq: integer(0), pages_read: integer(0), counts: checkCounts}, {heads: array(checkHead, 0, 100)}),
  }),
  'check.abandoned': object({type: literal('check.abandoned'), generation_id: uuid,
    reason: literal('account_changed', 'authorization_changed', 'paused', 'cursor_invalid', 'retry_exhausted', 'storage_lost')}),

  'generation.started': object({
    type: literal('generation.started'),
    generation_id: uuid,
    as_of: isoDateTime,
    authorization_revision: nonEmptyString,
  }),
  'inventory.member': object({
    type: literal('inventory.member'),
    generation_id: uuid,
    conversation_id: nonEmptyString,
  }),
  'inventory.ended': object({
    type: literal('inventory.ended'),
    generation_id: uuid,
    observed_at: isoDateTime,
  }),
  'conversation.history_started': object({
    type: literal('conversation.history_started'),
    generation_id: uuid,
    conversation_id: nonEmptyString,
    earliest_observed_at: nullable(isoDateTime),
    observed_at: isoDateTime,
  }),
  'conversation.head_reconciled': reconciledHead,
  'generation.closed': object({
    type: literal('generation.closed'),
    generation_id: uuid,
    closed_at: isoDateTime,
  }),
});

const observedChanges = {
  'chat.upsert': object({ type: literal('chat.upsert'), chat: rawChat }),
  'chat.delete': object({ type: literal('chat.delete'), chat_id: nonEmptyString }),
  'message.upsert': object({ type: literal('message.upsert'), message: rawMessage }),
  'message.delete': object({ type: literal('message.delete'), message_id: nonEmptyString, chat_id: nonEmptyString }),
  'coverage.observed': object({ type: literal('coverage.observed'), evidence: coverageEvidence }),
};
const changeShape = discriminated(observedChanges);
export const deliveryChange = discriminated({
  ...observedChanges,
  'delivery.gap': object({
    type: literal('delivery.gap'), reason: literal('expired', 'too_large'), discard_coverage_through_seq: integer(1),
  }),
});

export type RawIngestChange = Validated<typeof changeShape>;
export function rawIngestChange(value: unknown, path: string): asserts value is RawIngestChange {
  validated(changeShape, value, path);
}

export const captureRule = object({ resource: literal('chats', 'messages', 'presence'), url_pattern: nonEmptyString, enabled: boolean });
export const capturePolicy = object({ observation_interval_seconds: integer(5, 3600), rules: array(captureRule, 1) });
const historyAcquisitionShape = object({
  enabled: boolean,
  consent_revision: nullable(nonEmptyString),
  authorized_platform_creator_id: nullable(nonEmptyString),
  recent_window_days: integer(1, 365),
  page_size: integer(1, 100),
  pages_per_wake: integer(1),
  request_interval_ms: integer(0),
  retry_limit: integer(0),
});
export type HistoryAcquisition = Validated<typeof historyAcquisitionShape>;
export const historyAcquisition: Validator<HistoryAcquisition> = (value, path) => {
  const candidate = validated(historyAcquisitionShape, value, path);
  if (
    candidate.enabled === true
    && (candidate.consent_revision === null || candidate.authorized_platform_creator_id === null)
  ) {
    throw new ProtocolValidationError(
      path,
      'enabled history acquisition requires consent_revision and authorized_platform_creator_id',
    );
  }
};

export const catchupFreshness = object({
  status: literal('paused', 'checking', 'never_checked', 'behind', 'current'),
  reason: nullable(literal('user_paused', 'history_off', 'consent_needed', 'extension_offline', 'no_onlyfans_tab',
    'onlyfans_sleeping', 'account_changed', 'applying_settings', 'capture_off', 'extension_outdated',
    'catch_up', 'canary', 'awaiting_check', 'daily_cap', 'check_incomplete', 'not_observing', 'chats_unreadable')),
  gap_epoch: integer(0), uncertain_since: nullable(isoDateTime), check_id: nullable(uuid),
  last_closed_at: nullable(isoDateTime), observing_since: nullable(isoDateTime), evaluated_at: isoDateTime,
}, { unreadable_chats: integer(0), proven_until: nullable(isoDateTime) });

const utcDay: Validator<string> = (value, path) => {
  if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(value)
      || Number.isNaN(Date.parse(value)) || new Date(value).toISOString().slice(0, 10) !== value) {
    throw new ProtocolValidationError(path, 'expected UTC calendar day');
  }
};

const catchupAuth = {protocol_version: literal('2'), auth_ticket: nonEmptyString,
  agent_installation_id: uuid, creator_account_id: nonEmptyString};
export const captureStateReportRequest = object({
  ...catchupAuth, operation: literal('capture.state.report'), worker_instance_id: uuid,
  report_seq: integer(1), observing: boolean,
  reason: literal('ok', 'capture_off', 'consent_needed', 'no_onlyfans_tab', 'tab_frozen', 'tab_discarded',
    'hook_not_armed', 'reload_required', 'page_socket_closed', 'account_mismatch', 'storage_locked', 'paused'),
  tabs: object({armed: integer(0), frozen: integer(0), discarded: integer(0)}), page_socket_open: boolean,
  drops_since_last: object({expired: integer(0), rejected: integer(0)}),
  requests_since_last: object({canary_list: integer(0), catchup_list: integer(0), catchup_messages: integer(0),
    history_list: integer(0), history_messages: integer(0), identity: integer(0), retries: integer(0)}),
  utc_day: utcDay, automatic_pages_today: integer(0),
});
export const captureStateReportResponse = object({acknowledged_seq: integer(1)});
export const historyCheckBeginRequest = object({
  ...catchupAuth, operation: literal('history.check.begin'), request_id: uuid, worker_instance_id: uuid,
  trigger: literal('admission', 'tab_runnable', 'observing', 'alarm', 'renew'), config_revision: nonEmptyString,
  head_evidence: literal('none', 'timestamp', 'full'), active_check_id: nullable(uuid),
}, { include_owed_chats: boolean, coverage_generation_id: uuid });
export const historyCheckBeginResponse = discriminatedBy('result', {
  not_needed: object({result: literal('not_needed')}),
  deferred: object({result: literal('deferred'), retry_after_seconds: integer(1),
    reason: literal('grant_interval', 'daily_cap', 'not_runnable', 'history_incomplete', 'check_active')}),
  granted: object({result: literal('granted'), check_id: uuid, kind: literal('catch_up', 'canary'), gap_epoch: integer(0),
    uncertain_since: nullable(isoDateTime), granted_at: isoDateTime, blind: boolean, page_budget: integer(1),
    lease_expires_at: isoDateTime, resume: boolean}, {
    owed_chats: array(object({ conversation_id: nonEmptyString, platform_user_id: nullable(nonEmptyString) }), 0, 100),
  }),
});

export type RawChat = Validated<typeof rawChat>;
export type CoverageEvidence = Validated<typeof coverageEvidence>;
export type CaptureRule = Validated<typeof captureRule>;
export type CapturePolicy = Validated<typeof capturePolicy>;
export type CatchupFreshness = Validated<typeof catchupFreshness>;
export type CaptureStateReportRequest = Validated<typeof captureStateReportRequest>;
export type CaptureStateReportResponse = Validated<typeof captureStateReportResponse>;
export type HistoryCheckBeginRequest = Validated<typeof historyCheckBeginRequest>;
export type HistoryCheckBeginResponse = Validated<typeof historyCheckBeginResponse>;
export type CheckCounts = Validated<typeof checkCounts>;
export type CheckHead = Validated<typeof checkHead>;
