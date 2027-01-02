import { IDENTITY_ANSWER_FIELDS, isAnswerTime, validIdentityAnswer } from '../capture/envelopes.mts';
import { validProfileLabels } from '../capture/profile-labels.mts';
import { hasExactKeys, isRecord } from '../contracts/values.mts';
import { isCaptureEpoch, judge, type CaptureContext } from '../runtime/capture-context.mts';

export const PROVISIONING_IDENTITY_STORAGE_KEY = 'provisioning_authenticated_profile_v1';
export const PROVISIONING_IDENTITY_STORAGE_SCHEMA = 'ofca-provisioning-identities/v2';
export const MAX_CONTEXTS = 32;

/** When the site last refused the session, for each kind of window. */
export type Refusals = { ordinary?: number; private?: number };
export const windowKind = ({ incognito }: Pick<CaptureContext, 'incognito'>) => incognito === true ? 'private' : 'ordinary';

export async function loadStoredContexts(chromeApi: typeof chrome) {
  const stored = await new Promise<ReturnType<typeof normalizeContexts>>((resolve, reject) => {
    chromeApi.storage.session.get([PROVISIONING_IDENTITY_STORAGE_KEY], (values) => {
      const error = chromeApi.runtime?.lastError;
      if (error) reject(new Error(error.message));
      else resolve(normalizeContexts(values?.[PROVISIONING_IDENTITY_STORAGE_KEY]));
    });
  });
  const { contexts, refused } = stored, before = JSON.stringify(stored);
  for (const context of contexts) judge(context);
  for (const kind of ['ordinary', 'private'] as const) {
    if (refused[kind] !== undefined) refused[kind] = Math.min(refused[kind], Date.now());
  }
  // The clock was set back. Written now, so that no later reading judges the time again.
  if (JSON.stringify(stored) !== before) await saveContexts(chromeApi, contexts, refused);
  return stored;
}

export function saveContexts(chromeApi: typeof chrome, contexts: CaptureContext[], refused: Refusals) {
  const document = storedDocument(contexts, refused);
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
  const validKeys = hasExactKeys(value, [
    'sender_key',
    'tab_id',
    'document_id',
    'page_epoch',
    'observed_platform_id',
    'consent_epoch',
    ...['incognito', 'identity_conflict', 'display_name', 'username', ...IDENTITY_ANSWER_FIELDS]
      .filter(field => Object.hasOwn(value, field)),
  ]);
  return validKeys && validProfileLabels(value) && validIdentityAnswer(value)
    && (value.incognito === undefined || typeof value.incognito === 'boolean')
    && (value.identity_conflict === undefined || value.identity_conflict === true)
    && (value.observed_platform_id === null
      || ['identity_conflict', 'signed_out', 'prior_account_id'].every(field => value[field] === undefined))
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

function validRefusals(value: unknown): value is Refusals {
  return isRecord(value) && Object.entries(value).every(([kind, at]) => ['ordinary', 'private'].includes(kind) && isAnswerTime(at));
}

function normalizeContexts(value: unknown): { contexts: CaptureContext[]; refused: Refusals } {
  if (
    !isRecord(value)
    || !hasExactKeys(value, ['schema', 'contexts', ...(Object.hasOwn(value, 'refused') ? ['refused'] : [])])
    || value.schema !== PROVISIONING_IDENTITY_STORAGE_SCHEMA
    || !Array.isArray(value.contexts)
    || !validRefusals(value.refused ?? {})
  ) return { contexts: [], refused: {} };
  const contexts: unknown[] = value.contexts;
  return {
    contexts: contexts
      .filter(validStoredContext)
      .slice(-MAX_CONTEXTS)
      .map((context) => structuredClone(context)),
    refused: { ...value.refused ?? {} },
  };
}

function storedDocument(contexts: CaptureContext[], refused: Refusals) {
  return {
    schema: PROVISIONING_IDENTITY_STORAGE_SCHEMA,
    contexts: contexts.slice(-MAX_CONTEXTS).map((context) => structuredClone(context)),
    ...(Object.keys(refused).length ? { refused: { ...refused } } : {}),
  };
}
