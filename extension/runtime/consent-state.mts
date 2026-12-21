import { isRecord } from '../contracts/values.mts';
export const CONSENT_STORAGE_KEY = 'ofca_consent_v1';
export const CONSENT_POLICY_REVISION = '1';
export type ActiveMode = 'preview' | 'full';
export type ConsentMode = ActiveMode | 'off' | 'paused' | 'revoked';
export type ConsentPhase = ConsentMode | 'identity' | 'permission_required' | 'booting' | 'transitioning' | 'unavailable';
export interface ConsentState {
  schema: 'ofca-consent/v2';
  mode: ConsentMode;
  resume_mode: ActiveMode | null;
  policy_revision: string;
  updated_at: string | null;
  authorization_event_id: string | null;
  consent_epoch: string;
}

export function isActiveMode(mode: unknown): mode is ActiveMode {
  return mode === 'preview' || mode === 'full';
}

function isConsentMode(mode: unknown): mode is ConsentMode {
  return isActiveMode(mode) || mode === 'off' || mode === 'paused' || mode === 'revoked';
}

export function defaultConsentState(): ConsentState {
  return {
    schema: 'ofca-consent/v2',
    mode: 'off',
    resume_mode: null,
    policy_revision: CONSENT_POLICY_REVISION,
    updated_at: null,
    authorization_event_id: null,
    consent_epoch: crypto.randomUUID(),
  };
}

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

export function isUuid(value: unknown): value is string {
  return typeof value === 'string' && UUID.test(value);
}

export function fullCaptureMode(state: ConsentState | null) {
  return state?.mode === 'full' ? 'active'
    : state?.mode === 'paused' && state.resume_mode === 'full' ? 'paused' : null;
}

export function isConsentState(value: unknown): value is ConsentState {
  return isRecord(value) && value.schema === 'ofca-consent/v2' && Object.keys(value).length === 7
    && isConsentMode(value.mode)
    && (value.resume_mode === null || isActiveMode(value.resume_mode))
    && (value.updated_at === null || (typeof value.updated_at === 'string' && Number.isFinite(Date.parse(value.updated_at))))
    && typeof value.policy_revision === 'string' && isUuid(value.consent_epoch)
    && (value.authorization_event_id === null || isUuid(value.authorization_event_id));
}

export function validatedState(value: unknown): ConsentState {
  if (!isConsentState(value)) return defaultConsentState();
  const state = structuredClone(value);
  if (state.mode === 'revoked' || state.mode === 'off') state.authorization_event_id = null;
  if (state.policy_revision !== CONSENT_POLICY_REVISION && isActiveMode(state.mode)) {
    state.resume_mode = state.mode;
    state.mode = 'paused';
    state.consent_epoch = crypto.randomUUID();
  }
  return state;
}
