import { validProfileLabels } from '../capture/profile-labels.mts';
import { hasExactKeys, isRecord } from '../contracts/values.mts';
import { isCaptureEpoch, type CaptureContext } from '../runtime/capture-context.mts';

export const PROVISIONING_IDENTITY_STORAGE_KEY = 'provisioning_authenticated_profile_v1';
export const PROVISIONING_IDENTITY_STORAGE_SCHEMA = 'ofca-provisioning-identities/v2';
export const MAX_CONTEXTS = 32;

export function loadStoredContexts(chromeApi: typeof chrome) {
  return new Promise<CaptureContext[]>((resolve, reject) => {
    chromeApi.storage.session.get([PROVISIONING_IDENTITY_STORAGE_KEY], (stored) => {
      const error = chromeApi.runtime?.lastError;
      if (error) reject(new Error(error.message));
      else resolve(normalizeContexts(stored?.[PROVISIONING_IDENTITY_STORAGE_KEY]));
    });
  });
}

export function saveContexts(chromeApi: typeof chrome, contexts: CaptureContext[]) {
  const document = storedDocument(contexts);
  return new Promise<CaptureContext[]>((resolve, reject) => {
    chromeApi.storage.session.set({ [PROVISIONING_IDENTITY_STORAGE_KEY]: document }, () => {
      const error = chromeApi.runtime?.lastError;
      if (error) reject(new Error(error.message));
      else resolve(document.contexts);
    });
  });
}

function validStoredContext(value: unknown): value is CaptureContext {
  if (!isRecord(value)) return false;
  const keys = Object.keys(value);
  const baseKeys = [
    'sender_key',
    'tab_id',
    'document_id',
    'page_epoch',
    'observed_platform_id',
    'consent_epoch',
    ...['incognito'].filter(field => Object.hasOwn(value, field)),
    ...['display_name', 'username'].filter(field => Object.hasOwn(value, field)),
  ];
  const validKeys = keys.length === baseKeys.length
    ? hasExactKeys(value, baseKeys)
    : hasExactKeys(value, [...baseKeys, 'identity_conflict']);
  return validKeys && validProfileLabels(value)
    && (value.incognito === undefined || typeof value.incognito === 'boolean')
    && (value.identity_conflict === undefined || value.identity_conflict === true)
    && typeof value.sender_key === 'string'
    && value.sender_key.length > 0
    && typeof value.tab_id === 'number' && Number.isInteger(value.tab_id)
    && typeof value.document_id === 'string'
    && value.document_id.length > 0
    && value.sender_key === `${value.tab_id}:${value.document_id}`
    && isCaptureEpoch(value.consent_epoch)
    && isCaptureEpoch(value.page_epoch)
    && (
      value.observed_platform_id === null
      || (
        typeof value.observed_platform_id === 'string'
        && value.observed_platform_id.length >= 1
        && value.observed_platform_id.length <= 200
      )
    );
}

function normalizeContexts(value: unknown): CaptureContext[] {
  if (
    !isRecord(value)
    || !hasExactKeys(value, ['schema', 'contexts'])
    || value.schema !== PROVISIONING_IDENTITY_STORAGE_SCHEMA
    || !Array.isArray(value.contexts)
  ) return [];
  const contexts: unknown[] = value.contexts;
  return contexts
    .filter(validStoredContext)
    .slice(-MAX_CONTEXTS)
    .map((context) => structuredClone(context));
}

function storedDocument(contexts: CaptureContext[]) {
  return {
    schema: PROVISIONING_IDENTITY_STORAGE_SCHEMA,
    contexts: contexts.slice(-MAX_CONTEXTS).map((context) => structuredClone(context)),
  };
}
