import { CAPTURE_LIMITS, fitsUtf8 } from './limits.mts';
import { hasExactKeys, isRecord, oneOf } from '../contracts/values.mts';
import { validProfileLabels, type ProfileLabels } from './profile-labels.mts';
import { isPassiveObservation, type MessageObservation } from '../protocol/message-observation.mts';

export const CAPTURE_MESSAGE_TYPE = 'ofca.capture.observation';
export const CAPTURE_PROTOCOL_VERSION = '3';
export const CAPTURE_DELIVERY_TYPE = 'ofca.capture.delivery';
export const CAPTURE_DELIVERY_VERSION = 1;
export const PREVIEW_MESSAGE_TYPE = 'ofca.preview.observation';
export const PREVIEW_PROTOCOL_VERSION = 2;
export const PAGE_CONTROL_MESSAGE_TYPE = 'ofca.capture.control';
// Older bridges can answer a paused status with a delayed resume.
export const PAGE_CONTROL_VERSION = 3;
// Replace readers that kept profile labels across mode changes or sent the reading time as a chat's
// activity time. Both wire formats keep their version.
export const CAPTURE_CONTROLLER_VERSION = `${CAPTURE_PROTOCOL_VERSION}:${PAGE_CONTROL_VERSION}:4`;
export const PAGE_CONTROL_STATUS_TYPE = 'ofca.capture.control.status';
export const CAPTURE_STATE_QUERY_TYPE = 'ofca.capture.state.query';
export const PROVISIONING_IDENTITY_MESSAGE_TYPE = 'ofca.provisioning.identity.update';
export const PROVISIONING_IDENTITY_RESET_TYPE = 'ofca.provisioning.identity.reset';
export const PROVISIONING_IDENTITY_VERSION = 1;

const UUID_V4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

export type CaptureMode = 'identity' | 'preview' | 'full';

export interface PageStatus {
  mode: CaptureMode;
  active: boolean;
  forwarding: boolean;
  ws2_socket_open: boolean;
}

export interface ChatRecord {
  chat_id: string;
  platform_user_id: string;
  display_name: string | null;
  updated_at: string | null;
}

export interface MessageRecord {
  message_id: string;
  chat_id: string;
  sender_platform_user_id: string;
  text: string;
  sent_at: string;
  direction: 'inbound' | 'outbound';
  observation?: MessageObservation;
}

export interface DiagnosticObservation {
  event_type: 'hook.diagnostic';
  source_event_type: 'http.response' | 'websocket.message';
  code: 'invalid_json' | 'unrecognized_payload' | 'capture_too_large';
  observed_at: string;
  source_path: string;
}

export type RecordObservation = {
  observed_at: string;
  source_path: string;
  creator_platform_user_id: string | null;
  context_chat_id: string | null;
  page_epoch: string;
} & (
  | { event_type: 'chat.observed'; record: ChatRecord }
  | { event_type: 'message.observed'; record: MessageRecord }
);

export type CaptureObservation = RecordObservation | DiagnosticObservation;

export interface CaptureEnvelope {
  type: typeof CAPTURE_MESSAGE_TYPE;
  protocol_version: typeof CAPTURE_PROTOCOL_VERSION;
  observation: CaptureObservation;
}

export interface CaptureDelivery {
  type: typeof CAPTURE_DELIVERY_TYPE;
  version: typeof CAPTURE_DELIVERY_VERSION;
  delivery_id: string;
  created_at_ms: number;
  consent_epoch: string;
  observation: CaptureObservation;
}

export type PreviewObservation = {
  observed_at: string;
  activity_at: string;
  creator_id: string;
  record_id: string;
} & (
  | { kind: 'chat' }
  | { kind: 'message'; chat_id: string; direction: MessageRecord['direction'] | 'unknown' }
);

export interface PreviewEnvelope {
  type: typeof PREVIEW_MESSAGE_TYPE;
  version: typeof PREVIEW_PROTOCOL_VERSION;
  observation: PreviewObservation;
}

export type ProvisioningIdentityEnvelope = {
  version: typeof PROVISIONING_IDENTITY_VERSION;
  page_epoch: string;
  /** When the request for a name was sent, or when any other answer arrived. A page that
   * only waits for its account has no answer, so its reset carries no time. */
  answered_at?: number | undefined;
  /** The account this page named before, if it names none now. That confirms nothing. */
  prior_account_id?: string;
} & (
  | { type: typeof PROVISIONING_IDENTITY_RESET_TYPE; /** The site refused the session. */ signed_out?: true }
  | { type: typeof PROVISIONING_IDENTITY_MESSAGE_TYPE;
      authenticated_profile: (ProfileLabels & { creator_account_id: string }) | null }
);

export function isPageStatus(value: unknown): value is PageStatus {
  return isRecord(value)
    && hasExactKeys(value, ['mode', 'active', 'forwarding', 'ws2_socket_open'])
    && oneOf(value.mode, ['identity', 'preview', 'full'])
    && typeof value.active === 'boolean' && typeof value.forwarding === 'boolean'
    && typeof value.ws2_socket_open === 'boolean';
}

function isIdentifier(value: unknown): value is string {
  return typeof value === 'string' && value.length >= 1 && value.length <= 200;
}

function isTimestamp(value: unknown): value is string {
  return typeof value === 'string' && Number.isFinite(Date.parse(value));
}

function isPageEpoch(value: unknown): value is string {
  return typeof value === 'string' && UUID_V4.test(value);
}

function isSourcePath(value: unknown): value is string {
  return typeof value === 'string'
    && value.startsWith('/')
    && value.length <= 2048;
}

function isChatRecord(value: unknown): value is ChatRecord {
  return isRecord(value)
    && hasExactKeys(value, ['chat_id', 'platform_user_id', 'display_name', 'updated_at'])
    && isIdentifier(value.chat_id)
    && isIdentifier(value.platform_user_id)
    && (value.display_name === null || fitsUtf8(value.display_name, CAPTURE_LIMITS.displayNameBytes))
    && (value.updated_at === null || isTimestamp(value.updated_at));
}

function isMessageRecord(value: unknown): value is MessageRecord {
  return isRecord(value)
    && hasExactKeys(value, [
      'message_id',
      'chat_id',
      'sender_platform_user_id',
      'text',
      'sent_at',
      'direction',
      ...(Object.hasOwn(value, 'observation') ? ['observation'] : []),
    ])
    && isIdentifier(value.message_id)
    && (!Object.hasOwn(value, 'observation') || isPassiveObservation(value.observation, value.message_id))
    && isIdentifier(value.chat_id)
    && isIdentifier(value.sender_platform_user_id)
    && fitsUtf8(value.text, CAPTURE_LIMITS.textBytes)
    && isTimestamp(value.sent_at)
    && oneOf(value.direction, ['inbound', 'outbound']);
}

export function isCaptureObservation(value: unknown): value is CaptureObservation {
  if (!isRecord(value)) return false;
  if (value.event_type === 'hook.diagnostic') {
    return hasExactKeys(value, [
      'event_type',
      'source_event_type',
      'code',
      'observed_at',
      'source_path',
    ])
      && oneOf(value.source_event_type, ['http.response', 'websocket.message'])
      && oneOf(value.code, ['invalid_json', 'unrecognized_payload', 'capture_too_large'])
      && isTimestamp(value.observed_at)
      && isSourcePath(value.source_path);
  }
  if (!hasExactKeys(value, [
    'event_type',
    'observed_at',
    'source_path',
    'creator_platform_user_id',
    'context_chat_id',
    'page_epoch',
    'record',
  ])) return false;
  if (
    !isTimestamp(value.observed_at)
    || !isSourcePath(value.source_path)
    || !isPageEpoch(value.page_epoch)
    || (value.creator_platform_user_id !== null && !isIdentifier(value.creator_platform_user_id))
    || (value.context_chat_id !== null && !isIdentifier(value.context_chat_id))
  ) return false;
  if (value.event_type === 'chat.observed') return isChatRecord(value.record);
  if (value.event_type === 'message.observed') return isMessageRecord(value.record);
  return false;
}

export function isCaptureEnvelope(value: unknown): value is CaptureEnvelope {
  return isRecord(value)
    && hasExactKeys(value, ['type', 'protocol_version', 'observation'])
    && value.type === CAPTURE_MESSAGE_TYPE
    && value.protocol_version === CAPTURE_PROTOCOL_VERSION
    && isCaptureObservation(value.observation)
    && fitsUtf8(JSON.stringify(value), CAPTURE_LIMITS.envelopeBytes);
}

export function isCaptureDelivery(value: unknown): value is CaptureDelivery {
  return isRecord(value)
    && hasExactKeys(value, ['type', 'version', 'delivery_id', 'created_at_ms', 'consent_epoch', 'observation'])
    && value.type === CAPTURE_DELIVERY_TYPE
    && value.version === CAPTURE_DELIVERY_VERSION
    && isPageEpoch(value.delivery_id)
    && isPageEpoch(value.consent_epoch)
    && typeof value.created_at_ms === 'number'
    && Number.isSafeInteger(value.created_at_ms)
    && value.created_at_ms >= 0
    && isCaptureObservation(value.observation)
    && fitsUtf8(JSON.stringify(value), CAPTURE_LIMITS.envelopeBytes);
}

export function isPreviewObservation(value: unknown): value is PreviewObservation {
  if (!isRecord(value) || !isTimestamp(value.observed_at) || !isTimestamp(value.activity_at)
    || !isIdentifier(value.creator_id) || !isIdentifier(value.record_id)) return false;
  if (value.kind === 'chat') {
    return hasExactKeys(value, ['kind', 'observed_at', 'activity_at', 'creator_id', 'record_id']);
  }
  return value.kind === 'message'
    && hasExactKeys(value, ['kind', 'observed_at', 'activity_at', 'creator_id', 'record_id', 'chat_id', 'direction'])
    && isIdentifier(value.chat_id)
    && oneOf(value.direction, ['inbound', 'outbound', 'unknown']);
}

export function isPreviewEnvelope(value: unknown): value is PreviewEnvelope {
  return isRecord(value)
    && hasExactKeys(value, ['type', 'version', 'observation'])
    && value.type === PREVIEW_MESSAGE_TYPE
    && value.version === PREVIEW_PROTOCOL_VERSION
    && isPreviewObservation(value.observation);
}

/** What an identity answer can carry, as sent and as stored. */
export const IDENTITY_ANSWER_FIELDS = ['answered_at', 'prior_account_id', 'signed_out'];
export function isAnswerTime(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0;
}
export function validIdentityAnswer(value: Record<string, unknown>) {
  const { answered_at: answeredAt, prior_account_id: prior, signed_out: signedOut } = value;
  return (answeredAt === undefined || isAnswerTime(answeredAt))
    && (prior === undefined || isIdentifier(prior)) && (signedOut === undefined || signedOut === true);
}

export function isProvisioningIdentityEnvelope(value: unknown): value is ProvisioningIdentityEnvelope {
  if (!isRecord(value)) return false;
  const reset = value.type === PROVISIONING_IDENTITY_RESET_TYPE;
  if (
    (!reset && value.type !== PROVISIONING_IDENTITY_MESSAGE_TYPE)
    || !hasExactKeys(value, ['type', 'version', 'page_epoch', ...(reset ? [] : ['authenticated_profile']),
      ...IDENTITY_ANSWER_FIELDS.filter(field => Object.hasOwn(value, field))])
    || value.version !== PROVISIONING_IDENTITY_VERSION
    || !isPageEpoch(value.page_epoch)
    || !validIdentityAnswer(value)
    || (!reset && Object.hasOwn(value, 'signed_out'))
  ) return false;
  const profile = value.authenticated_profile;
  if (reset || profile === null) return true;
  return isRecord(profile) && !Object.hasOwn(value, 'prior_account_id')
    && hasExactKeys(profile, ['creator_account_id',
      ...['display_name', 'username'].filter(field => Object.hasOwn(profile, field))])
    && validProfileLabels(profile)
    && isIdentifier(profile.creator_account_id);
}
