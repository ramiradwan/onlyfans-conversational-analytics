import type { CaptureDelivery, RecordObservation } from '../capture/envelopes.mts';
import type { ProfileLabels } from '../capture/profile-labels.mts';
import { isRecord } from '../contracts/values.mts';

export interface CaptureContext extends ProfileLabels {
  sender_key: string;
  tab_id: number;
  document_id: string;
  page_epoch: string;
  observed_platform_id: string | null;
  consent_epoch: string;
  incognito?: boolean;
  identity_conflict?: true;
}

export interface CaptureConsent { mode: string; consent_epoch: string }

interface CaptureAdmission {
  sender: chrome.runtime.MessageSender;
  extensionId: string;
  context: CaptureContext | null;
  configuration: {
    creator_account_id: string;
    history_acquisition?: { authorized_platform_creator_id?: string | null } | null;
  } | null | undefined;
  boundCreatorAccountId: string | undefined;
  observation: RecordObservation;
  consent: CaptureConsent | null | undefined;
  delivery: CaptureDelivery;
}

const UUID_V4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const CONTEXT_ERROR_CODES = new Set([
  'account_mismatch',
  'capture_disabled',
  'identity_required',
  'invalid_sender',
  'stale_capture_context',
]);

function captureContextError(code: string) {
  return Object.assign(new Error(code), { code, retryable: false });
}

export function isCaptureEpoch(value: unknown): value is string {
  return typeof value === 'string' && UUID_V4.test(value);
}

export function isCaptureContextError(error: unknown): error is { code: string } {
  return isRecord(error) && typeof error.code === 'string' && CONTEXT_ERROR_CODES.has(error.code);
}

export function captureSender(sender: chrome.runtime.MessageSender, extensionId: string) {
  let origin = null;
  try {
    origin = typeof sender?.url === 'string' ? new URL(sender.url).origin : null;
  } catch {
    origin = null;
  }
  if (
    sender?.id !== extensionId
    || sender?.frameId !== 0
    || typeof sender?.tab?.id !== 'number'
    || !Number.isInteger(sender.tab.id)
    || typeof sender?.documentId !== 'string'
    || sender.documentId.length === 0
    || origin !== 'https://onlyfans.com'
    || (
      sender.documentLifecycle !== undefined
      && sender.documentLifecycle !== 'active'
    )
  ) throw captureContextError('invalid_sender');
  const { id: tabId, incognito } = sender.tab;
  const { documentId } = sender;
  return { tabId, documentId, incognito: incognito === true, senderKey: `${tabId}:${documentId}` };
}

export function captureSenderKey(sender: chrome.runtime.MessageSender, extensionId: string) {
  return captureSender(sender, extensionId).senderKey;
}

export function assertCaptureContext({
  sender,
  extensionId,
  context,
  configuration,
  boundCreatorAccountId,
  observation,
  consent,
  delivery,
}: CaptureAdmission) {
  const senderKey = captureSenderKey(sender, extensionId);
  if (consent?.mode !== 'full') throw captureContextError('capture_disabled');
  if (
    typeof boundCreatorAccountId !== 'string'
    || boundCreatorAccountId.length === 0
    || configuration?.creator_account_id !== boundCreatorAccountId
  ) throw captureContextError('account_mismatch');

  const expectedPlatformId = configuration
    ?.history_acquisition
    ?.authorized_platform_creator_id;
  if (typeof expectedPlatformId !== 'string' || expectedPlatformId.length === 0) {
    throw captureContextError('identity_required');
  }
  if (
    !context
    || context.identity_conflict === true
    || !isCaptureEpoch(consent.consent_epoch)
    || context.consent_epoch !== consent.consent_epoch
    || delivery?.consent_epoch !== consent.consent_epoch
    || context.sender_key !== senderKey
    || !isCaptureEpoch(context.page_epoch)
    || !isCaptureEpoch(observation?.page_epoch)
    || context.page_epoch !== observation.page_epoch
  ) throw captureContextError('stale_capture_context');
  if (
    context.observed_platform_id !== expectedPlatformId
    || observation.creator_platform_user_id !== expectedPlatformId
  ) throw captureContextError('account_mismatch');
  return expectedPlatformId;
}
