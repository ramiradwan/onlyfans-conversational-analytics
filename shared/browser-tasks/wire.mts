// Closed, bounded Product-owned browser task messages. No message grants consent.
export const PORT = 'ofca.browser-task.v1';
export const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/u;
export const EXTENSION = /^[a-p]{32}$/u;
const DIGEST = /^[a-f0-9]{64}$/u;
export const PURPOSES = ['browser.access', 'browser.identity', 'browser.authentication', 'browser.pairing-confirmation', 'browser.history-permission'] as const;
export const STATES = ['unavailable', 'needs-consent', 'needs-permission', 'needs-account', 'ready', 'paused'] as const;
const taskStates = ['pending', 'accepted', 'outcome_unknown', 'completed', 'cancelled', 'expired'] as const;
export type Task = {
  task_id: string; journey_id: string; operation_id: string; admission_generation: string;
  purpose: typeof PURPOSES[number]; scope_digest: string; source_revision: number;
  state: typeof taskStates[number]; expires_at: number;
};
export type Participant = { instance_id: string; draft_scope_id: string; disclosure_bundle_id: string };
export type Ceremony = {
  entry_url: string; ceremony_id: string; attempt_id: string; expires_at: string; preparation_recovery?: true;
  completion: { mode: 'system-browser' } | { mode: 'extension-auth-flow'; return_uri: string };
};
export type Payload = {
  profile: 'browser-task.v1'; task: Task; extension_id: string; ceremony: Ceremony | null;
  entry_source: 'desktop' | 'extension'; participant: Participant | null; creator_account_id: string | null;
};
export type Observation = Participant & Pick<Task, 'task_id' | 'journey_id' | 'admission_generation'> & {
  profile: 'browser-task-observation.v1'; extension_id: string; epoch: string; revision: number;
  account_generation: number; consent_generation: number; state: typeof STATES[number];
  creator_account_id: string | null; creator_display_name?: string; creator_username?: string;
};
type TaskRef = Pick<Task, 'task_id' | 'admission_generation'>;
export type Authentication = TaskRef & {
  type: 'authentication'; state: 'idle' | 'opening' | 'checking' | 'closed';
  notification: null | { ceremony_id: string; attempt_id: string; notification: 'changed' | 'retired' | 'unavailable' };
};
type Control<Action extends string> = { type: 'session.control'; id: string; action: Action };
export type BrowserTaskControl = Control<'browser.task'> & {
  payload: Payload & { task: Task & { purpose: 'browser.authentication' }; creator_account_id: string; ceremony: Ceremony };
};
export type BrowserTaskEnd = Control<typeof END_CONTROL> & TaskRef;
export type BrowserTaskWaiting = Control<typeof WAITING_CONTROL> & { operation_id: string; expires_at: number };
export type BrowserTaskWaitingEnd = Control<typeof WAITING_END_CONTROL> & { operation_id: string };
export type PairingComparison = TaskRef & { type: 'pairing'; state: 'compare'; comparison_code: string };
export type SavedPairing = TaskRef & { type: 'pairing-saved' };
export type PairingCompleted = TaskRef & { type: 'pairing-completed' };

const matches = (pattern: RegExp, value: unknown) => typeof value === 'string' && pattern.test(value);
const oneOf = (choices: readonly string[], value: unknown) => typeof value === 'string' && choices.includes(value);
const record = (value: unknown): value is Record<string, unknown> => !!value && typeof value === 'object';
export const exact = (value: unknown, keys: readonly string[]): value is Record<string, unknown> => value !== null && typeof value === 'object' && !Array.isArray(value)
  && Object.keys(value).length === keys.length && keys.every(key => Object.hasOwn(value, key));
const generation = (value: unknown) => typeof value === 'number' && Number.isSafeInteger(value) && value >= 0;
export function isTask(value: unknown): value is Task {
  return exact(value, ['task_id', 'journey_id', 'operation_id', 'purpose', 'scope_digest', 'source_revision', 'admission_generation', 'state', 'expires_at'])
    && ['task_id', 'journey_id', 'operation_id', 'admission_generation'].every(key => matches(UUID, value[key]))
    && oneOf(PURPOSES, value.purpose) && matches(DIGEST, value.scope_digest) && generation(value.source_revision)
    && oneOf(taskStates, value.state)
    && typeof value.expires_at === 'number' && Number.isFinite(value.expires_at) && value.expires_at > 0;
}
export function isParticipant(value: unknown): value is Participant {
  return exact(value, ['instance_id', 'draft_scope_id', 'disclosure_bundle_id'])
    && matches(UUID, value.instance_id) && matches(UUID, value.draft_scope_id) && matches(DIGEST, value.disclosure_bundle_id);
}
export function isPayload(value: unknown): value is Payload {
  return payloadEnvelope(value)
    && (value.task.purpose === 'browser.authentication' ? isCeremony(value.ceremony) : value.ceremony === null);
}
// Brain may report completed work after withdrawing its launch authority. This
// projection is never accepted as an extension attachment or dispatch payload.
export function isPayloadProjection(value: unknown): value is Payload {
  return isPayload(value) || payloadEnvelope(value) && value.task.state === 'completed' && value.ceremony === null;
}
// A sign-in task read before its ceremony exists. Its helper port may only prepare: the extension reads
// and holds the owner in memory, writes nothing, and attaches once the ceremony arrives.
export function isPreparingPayload(value: unknown): value is Payload & { ceremony: null } {
  return payloadEnvelope(value) && value.task.purpose === 'browser.authentication'
    && value.task.state === 'pending' && value.ceremony === null;
}
function payloadEnvelope(value: unknown): value is Omit<Payload, 'ceremony'> & { ceremony: unknown } {
  return exact(value, ['profile', 'task', 'extension_id', 'ceremony', 'entry_source', 'participant', 'creator_account_id'])
    && value.profile === 'browser-task.v1' && isTask(value.task) && matches(EXTENSION, value.extension_id)
    && oneOf(['desktop', 'extension'], value.entry_source) && (value.participant === null || isParticipant(value.participant))
    && (value.creator_account_id === null || typeof value.creator_account_id === 'string' && /^[A-Za-z0-9][A-Za-z0-9._~-]{0,127}$/u.test(value.creator_account_id));
}
function isCeremony(value: unknown): value is Ceremony {
  return exact(value, ['entry_url', 'ceremony_id', 'attempt_id', 'completion', 'expires_at',
    ...(record(value) && value.preparation_recovery === true ? ['preparation_recovery'] : [])])
    && typeof value.entry_url === 'string' && value.entry_url.length <= 2048
    && /^https:\/\/[^/?#@]+\/onboarding\/browser-ceremonies\/[A-Za-z0-9_-]{43}(?:\/passkey-enrollment)?$/u.test(value.entry_url)
    && matches(/^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/u, value.ceremony_id)
    && matches(/^[A-Za-z0-9_-]{43}$/u, value.attempt_id)
    && typeof value.expires_at === 'string' && value.expires_at.length <= 40 && Number.isFinite(Date.parse(value.expires_at))
    && (exact(value.completion, ['mode']) && value.completion.mode === 'system-browser'
      || exact(value.completion, ['mode', 'return_uri']) && value.completion.mode === 'extension-auth-flow'
        && matches(/^https:\/\/[a-p]{32}\.chromiumapp\.org\/browser-ceremony\/v1\/complete$/u, value.completion.return_uri));
}
export function isObservation(value: unknown): value is Observation {
  if (!record(value)) return false;
  const labels = ['creator_display_name', 'creator_username'].filter(field => Object.hasOwn(value, field));
  const validLabels = labels.every(field => value.creator_account_id !== null && typeof value[field] === 'string'
    && value[field].length > 0 && [...value[field]].length <= (field === 'creator_display_name' ? 80 : 128)
    && value[field] === value[field].trim() && !/[\u0000-\u001f\u007f-\u009f\u202a-\u202e\u2066-\u2069]/u.test(value[field]));
  if (!validLabels) return false;
  return exact(value, ['profile', 'task_id', 'journey_id', 'admission_generation', 'extension_id', 'instance_id', 'epoch', 'revision',
    'account_generation', 'consent_generation', 'draft_scope_id', 'disclosure_bundle_id', 'state', 'creator_account_id', ...labels])
    && value.profile === 'browser-task-observation.v1'
    && ['task_id', 'journey_id', 'admission_generation', 'instance_id', 'epoch', 'draft_scope_id'].every(key => matches(UUID, value[key]))
    && ['revision', 'account_generation', 'consent_generation'].every(key => generation(value[key]))
    && matches(EXTENSION, value.extension_id) && matches(DIGEST, value.disclosure_bundle_id) && oneOf(STATES, value.state)
    && (oneOf(['ready', 'paused'], value.state)
      ? typeof value.creator_account_id === 'string' && /^[A-Za-z0-9][A-Za-z0-9._~-]{0,127}$/u.test(value.creator_account_id)
      : value.creator_account_id === null);
}
export function sameTask(value: Pick<Task, 'task_id' | 'journey_id' | 'admission_generation'>, task: Task) {
  return value.task_id === task.task_id && value.journey_id === task.journey_id && value.admission_generation === task.admission_generation;
}
export function isAuthentication(value: unknown, payload: Payload): value is Authentication {
  if (!record(value) || !payload.ceremony) return false;
  const notification = value.notification;
  return payload.task.purpose === 'browser.authentication'
    && exact(value, ['type', 'task_id', 'admission_generation', 'state', 'notification']) && value.type === 'authentication'
    && value.task_id === payload.task.task_id && value.admission_generation === payload.task.admission_generation
    && oneOf(['idle', 'opening', 'checking', 'closed'], value.state)
    && (value.state === 'checking' ? exact(notification, ['ceremony_id', 'attempt_id', 'notification'])
      && notification.ceremony_id === payload.ceremony.ceremony_id && notification.attempt_id === payload.ceremony.attempt_id
      && oneOf(['changed', 'retired', 'unavailable'], notification.notification) : notification === null);
}
export function isBrowserTaskControl(value: unknown): value is BrowserTaskControl {
  return exact(value, ['type', 'id', 'action', 'payload']) && value.type === 'session.control'
    && value.action === 'browser.task' && isPayload(value.payload)
    && value.id === value.payload.task.task_id && value.payload.creator_account_id !== null
    && value.payload.task.purpose === 'browser.authentication';
}
// Brain to extension, paired route only, after this channel advertised it. It carries no outcome.
export const END_CONTROL = 'browser.task.end';
export function isBrowserTaskEnd(value: unknown): value is BrowserTaskEnd {
  return exact(value, ['type', 'id', 'action', 'task_id', 'admission_generation']) && value.type === 'session.control'
    && value.action === END_CONTROL && matches(UUID, value.id) && matches(UUID, value.task_id) && matches(UUID, value.admission_generation);
}
// Brain to extension, paired route only, after this channel advertised it with
// `agent.browser-task.waiting`. A waiting window carries no ceremony and no authority.
export const WAITING_CONTROL = 'browser.task.waiting';
export const WAITING_END_CONTROL = 'browser.task.waiting.end';
export function isBrowserTaskWaiting(value: unknown): value is BrowserTaskWaiting {
  return exact(value, ['type', 'id', 'action', 'operation_id', 'expires_at']) && value.type === 'session.control'
    && value.action === WAITING_CONTROL && matches(UUID, value.id) && matches(UUID, value.operation_id)
    && typeof value.expires_at === 'number' && Number.isSafeInteger(value.expires_at) && value.expires_at > 0;
}
export function isBrowserTaskWaitingEnd(value: unknown): value is BrowserTaskWaitingEnd {
  return exact(value, ['type', 'id', 'action', 'operation_id']) && value.type === 'session.control'
    && value.action === WAITING_END_CONTROL && matches(UUID, value.id) && matches(UUID, value.operation_id);
}
export function isPairingComparison(value: unknown, payload: Payload): value is PairingComparison {
  return payload.task.purpose === 'browser.pairing-confirmation'
    && exact(value, ['type', 'task_id', 'admission_generation', 'state', 'comparison_code'])
    && value.type === 'pairing' && value.state === 'compare'
    && value.task_id === payload.task.task_id && value.admission_generation === payload.task.admission_generation
    && typeof value.comparison_code === 'string' && /^[0-9]{6}$/u.test(value.comparison_code);
}
export function isSavedPairing(value: unknown, payload: Payload): value is SavedPairing {
  return payload.task.purpose === 'browser.pairing-confirmation'
    && exact(value, ['type', 'task_id', 'admission_generation']) && value.type === 'pairing-saved'
    && value.task_id === payload.task.task_id && value.admission_generation === payload.task.admission_generation;
}
export function isPairingCompleted(value: unknown, payload: Payload): value is PairingCompleted {
  return payload.task.purpose === 'browser.pairing-confirmation'
    && exact(value, ['type', 'task_id', 'admission_generation']) && value.type === 'pairing-completed'
    && value.task_id === payload.task.task_id && value.admission_generation === payload.task.admission_generation;
}
export function helperGeneration(value: unknown, origin = 'http://bridge.localhost:17871') {
  try {
    if (typeof value !== 'string') return null;
    const url = new URL(value), fields = new URLSearchParams(url.hash.slice(1));
    const id = fields.get('presentation');
    return fields.size === 1 && matches(UUID, id) && url.href === `${origin}/browser-tasks#presentation=${id}` ? id : null;
  } catch { return null; }
}
