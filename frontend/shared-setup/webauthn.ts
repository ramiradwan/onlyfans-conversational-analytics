// eslint-disable-next-line import/extensions -- Runtime .mjs has a matching .d.mts declaration.
import { parseOnboardingJson } from '../../shared/onboarding/json.mjs';
import { validateEnrollment } from './generated-enrollment.js';
import { invalidateSavedEntry, receiveSavedEntry, savedDataEntry } from './saved-data-entry';

interface RegistrationOptions {
  challenge: string;
  rp: PublicKeyCredentialRpEntity;
  user: PublicKeyCredentialUserEntity & { id: string };
  pubKeyCredParams: PublicKeyCredentialParameters[];
  timeout?: number;
  authenticatorSelection?: AuthenticatorSelectionCriteria;
  attestation?: AttestationConveyancePreference;
}

export interface LoginOptions {
  challenge: string;
  rpId: string;
  allowCredentials: Array<PublicKeyCredentialDescriptor & { id: string }>;
  timeout?: number;
  userVerification?: UserVerificationRequirement;
}

/** Why the local service keeps this computer from opening analytics. */
export type AccessState = 'renewing' | 'expired' | 'removed';
/** The closed access values that the local service pushes to open pages. */
export type PushedAccess = 'available' | AccessState | 'unavailable';
type RefusedAccess = Exclude<PushedAccess, 'available'>;

const REFUSED_ACCESS: readonly RefusedAccess[] = ['renewing', 'expired', 'removed', 'unavailable'];
const PUSHED_ACCESS: readonly PushedAccess[] = ['available', ...REFUSED_ACCESS];
const ACCESS_EVENTS = '/api/v1/webauthn/session-state/events';
export const PASSKEY_STATUS_RETRY_DELAYS = [1000, 2000, 4000] as const;

function oneOf<T extends string>(values: readonly T[], value: unknown): value is T {
  return typeof value === 'string' && (values as readonly string[]).includes(value);
}

export interface LocalPasskeyState {
  enrolled: boolean;
  authenticated: boolean;
  nativeRequired?: true;
}

export interface WebAuthnApi {
  enroll(signal?: AbortSignal): Promise<void>;
  login(signal?: AbortSignal, nativeOnly?: boolean): Promise<void>;
  initial?(signal?: AbortSignal): Promise<boolean>;
  state?(signal: AbortSignal): Promise<LocalPasskeyState>;
  /** Receives each pushed access change until the signal ends. Never rejects. */
  watch?(signal: AbortSignal, receive: (access: PushedAccess, checkpoint?: boolean) => void): Promise<void>;
}

export class EnrollmentOutcomeError extends Error {
  constructor(readonly enrolled: boolean | null) {
    super('Passkey setup could not be confirmed.');
    this.name = 'EnrollmentOutcomeError';
  }
}

interface WebAuthnApiOptions {
  fetch?: typeof fetch;
  getCsrfToken?: () => string | null;
  setCsrfToken?: (value: string | null) => void;
  requestTimeoutMs?: number;
}

function csrfToken(): string | null {
  return document.querySelector<HTMLMetaElement>('meta[name="csrf-token"]')?.content || null;
}

function saveCsrfToken(value: string | null) {
  let meta = document.querySelector<HTMLMetaElement>('meta[name="csrf-token"]');
  if (value === null) { meta?.remove(); return; }
  if (!meta) { meta = document.createElement('meta'); meta.name = 'csrf-token'; document.head.append(meta); }
  meta.content = value;
}

function base64urlToArrayBuffer(value: string): ArrayBuffer {
  const base64 = value.replace(/-/g, '+').replace(/_/g, '/');
  const padded = base64.padEnd(Math.ceil(base64.length / 4) * 4, '=');
  const binary = atob(padded);
  const bytes = Uint8Array.from(binary, (character) => character.charCodeAt(0));
  return bytes.buffer;
}

function arrayBufferToBase64url(value: ArrayBuffer): string {
  const bytes = new Uint8Array(value);
  let binary = '';
  bytes.forEach((byte) => {
    binary += String.fromCharCode(byte);
  });
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function registrationCredential(credential: PublicKeyCredential) {
  const response = credential.response as AuthenticatorAttestationResponse;
  return {
    id: credential.id,
    rawId: arrayBufferToBase64url(credential.rawId),
    type: 'public-key',
    response: {
      clientDataJSON: arrayBufferToBase64url(response.clientDataJSON),
      attestationObject: arrayBufferToBase64url(response.attestationObject),
    },
  };
}

function loginCredential(credential: PublicKeyCredential) {
  const response = credential.response as AuthenticatorAssertionResponse;
  return {
    id: credential.id,
    rawId: arrayBufferToBase64url(credential.rawId),
    type: 'public-key',
    response: {
      clientDataJSON: arrayBufferToBase64url(response.clientDataJSON),
      authenticatorData: arrayBufferToBase64url(response.authenticatorData),
      signature: arrayBufferToBase64url(response.signature),
      userHandle: response.userHandle === null ? null : arrayBufferToBase64url(response.userHandle),
    },
  };
}

export async function requestLocalAssertion(options: LoginOptions, signal?: AbortSignal) {
  const selected = await navigator.credentials.get({
    signal,
    publicKey: {
      ...options,
      challenge: base64urlToArrayBuffer(options.challenge),
      allowCredentials: options.allowCredentials.map(allowed => ({
        ...allowed, id: base64urlToArrayBuffer(allowed.id),
      })),
    },
  }) as PublicKeyCredential | null;
  if (selected === null) throw new Error('No passkey selected');
  return loginCredential(selected);
}

const HELLO_REFUSALS = ['permission_required', 'foreground_required', 'cancelled', 'credential_unavailable'] as const;
type HelloRefusal = typeof HELLO_REFUSALS[number];

export class LoginOutcomeError extends Error {
  constructor(readonly stage: 'begin' | 'credential' | 'finish', readonly outcomeUnknown = false, readonly reason?: HelloRefusal) {
    super('Sign-in did not finish.');
    this.name = 'LoginOutcomeError';
  }
}

class RequestRefused extends Error {
  constructor(readonly status: number, readonly reason?: HelloRefusal) {
    super('Passkey request refused');
  }
}

export class WebAuthnStatusError extends Error {
  constructor(
    readonly kind: 'network' | 'session' | 'forbidden' | 'invalid' | 'unavailable' | 'access',
    readonly status?: number,
    /** The closed value a 409 named. Kind 'access' always carries a lapsed state. */
    readonly access: RefusedAccess | null = null,
  ) {
    super('Passkey status could not be read');
    this.name = 'WebAuthnStatusError';
  }
}

/** A 409 names why access is closed with one value from a closed set. */
async function refusal(response: Response): Promise<WebAuthnStatusError> {
  let value: unknown = null;
  try { value = parseOnboardingJson(await response.text()); } catch { /* A malformed refusal stays unavailable. */ }
  if (typeof value === 'object' && value !== null && Object.keys(value).length === 2
    && 'detail' in value && typeof value.detail === 'string' && 'access' in value) {
    const access = value.access;
    if (oneOf(REFUSED_ACCESS, access)) return new WebAuthnStatusError(access === 'unavailable' ? 'unavailable' : 'access', 409, access);
  }
  return new WebAuthnStatusError('invalid', 409);
}

/** The lapsed state a failed status read reported, or null. */
export function lapsedAccess(error: unknown): AccessState | null {
  return error instanceof WebAuthnStatusError && error.access !== null && error.access !== 'unavailable' ? error.access : null;
}

/**
 * Asks for one status read for each pushed access value that the last read did not observe.
 * Reads and ceremonies hold it, so a value pushed meanwhile is compared when they end.
 */
export class AccessFollower {
  private observed: PushedAccess | null = null;
  private pushed: PushedAccess | null = null;
  private holds = 0;
  private pending = false;
  private checkpoint = false;
  private refused = false;

  constructor(private readonly reread: () => void) {}

  push(value: PushedAccess, checkpoint = false) {
    if (this.refused && value === this.observed) return;
    this.refused = false;
    this.pushed = value;
    this.checkpoint ||= checkpoint;
    this.pending = true;
    this.settle();
  }

  reconcile() { this.push(this.pushed ?? 'available', true); }

  hold() { this.holds += 1; }

  /** A read passes what it observed. A ceremony passes nothing, so the last pushed value is compared again. */
  release(outcome?: PushedAccess | null) {
    this.holds = Math.max(0, this.holds - 1);
    if (outcome === undefined) this.pending = true;
    else this.observed = outcome;
    this.settle();
  }

  /** A definite refusal cannot be retried just because the same access hint is pushed again. */
  releaseRefused() {
    this.holds = Math.max(0, this.holds - 1);
    this.checkpoint = false;
    this.refused = true;
    this.observed = this.pushed;
    this.pending = false;
  }

  /** Ends a hold whose read was retired before it observed anything. */
  abandon() { this.holds = Math.max(0, this.holds - 1); this.pending = true; }

  private settle() {
    if (this.holds > 0 || !this.pending) return;
    this.pending = false;
    const check = this.checkpoint;
    this.checkpoint = false;
    if (check || this.pushed !== null && this.pushed !== this.observed) this.reread();
  }
}

function pushedFrame(data: string): PushedAccess {
  let value: unknown;
  try { value = parseOnboardingJson(data); } catch { throw new WebAuthnStatusError('invalid'); }
  if (typeof value !== 'object' || value === null || Object.keys(value).length !== 1 || !('access' in value)) {
    throw new WebAuthnStatusError('invalid');
  }
  const access = value.access;
  if (!oneOf(PUSHED_ACCESS, access)) throw new WebAuthnStatusError('invalid');
  return access;
}

/** Resolves after the delay, or at once when the signal ends. */
function pause(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    const finish = () => { clearTimeout(timer); signal.removeEventListener('abort', finish); resolve(); };
    const timer = setTimeout(finish, signal.aborted ? 0 : ms);
    signal.addEventListener('abort', finish, { once: true });
  });
}

/** Reads one access stream until it ends, goes quiet or carries an invalid frame. */
async function readAccessEvents(request: typeof fetch, parent: AbortSignal, receive: (access: PushedAccess, checkpoint?: boolean) => void): Promise<void> {
  if (parent.aborted) return;
  const connection = new AbortController();
  let reader: ReadableStreamDefaultReader<Uint8Array> | undefined;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const stop = () => { connection.abort(); void reader?.cancel().catch(() => undefined); };
  // Keepalives arrive at least every 15 seconds, so a silent stream is gone.
  const arm = (ms: number) => { clearTimeout(timer); timer = setTimeout(stop, ms); };
  parent.addEventListener('abort', stop, { once: true });
  try {
    arm(10_000);
    let response: Response;
    try {
      response = await request(ACCESS_EVENTS, {
        signal: connection.signal, credentials: 'same-origin', cache: 'no-store', redirect: 'error', headers: { Accept: 'text/event-stream' },
      });
    } catch { throw new WebAuthnStatusError('network'); }
    if (!response.ok || !response.body || response.headers.get('content-type')?.split(';')[0] !== 'text/event-stream') {
      throw new WebAuthnStatusError(response.status === 403 ? 'forbidden' : 'unavailable', response.status);
    }
    reader = response.body.getReader();
    const decoder = new TextDecoder('utf-8', { fatal: true });
    let pending = '', data = '', event = '';
    arm(45_000);
    for (;;) {
      const chunk = await reader.read();
      if (chunk.done || connection.signal.aborted) return;
      arm(45_000);
      pending += decoder.decode(chunk.value, { stream: true });
      let end: number;
      while ((end = pending.indexOf('\n')) >= 0) {
        const line = pending.slice(0, end).replace(/\r$/u, '');
        pending = pending.slice(end + 1);
        if (line.length > 1024) throw new WebAuthnStatusError('invalid');
        if (!line) {
          if (event === 'access' && data) receive(pushedFrame(data), true);
          else if (event === 'saved' && data) receiveSavedEntry(data);
          data = ''; event = '';
        } else if (line.startsWith('event:')) event = line.slice(6).trim();
        else if (line.startsWith('data:')) data += (data ? '\n' : '') + line.slice(5).replace(/^ /u, '');
        if (data.length > 256) throw new WebAuthnStatusError('invalid');
      }
      if (pending.length > 1024) throw new WebAuthnStatusError('invalid');
    }
  } finally {
    clearTimeout(timer);
    parent.removeEventListener('abort', stop);
    connection.abort();
    if (reader) { await reader.cancel().catch(() => undefined); reader.releaseLock(); }
  }
}

/** Bound the response body as well as the fetch, and retire all work on unmount. */
async function bounded<T>(operation: (signal: AbortSignal) => Promise<T>, parent: AbortSignal | undefined, ms: number): Promise<T> {
  const controller = new AbortController();
  const abort = () => controller.abort();
  if (parent?.aborted) throw new DOMException('Operation ended', 'AbortError');
  parent?.addEventListener('abort', abort, { once: true });
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([new Promise<T>((_resolve, reject) => {
      controller.signal.addEventListener('abort', () => reject(new DOMException('Operation ended', 'AbortError')), { once: true });
      timer = setTimeout(abort, ms);
    }), operation(controller.signal)]);
  } finally {
    clearTimeout(timer); parent?.removeEventListener('abort', abort);
  }
}

export async function windowsHelloHeaders(signal: AbortSignal, request: typeof fetch = globalThis.fetch): Promise<Record<string, string>> {
  const generation = sessionStorage.getItem('desktop-presentation');
  if (!generation || !/^[0-9a-f-]{36}$/u.test(generation)) throw new Error('Desktop presentation unavailable');
  const response = await request('/api/v1/desktop/session', {
    signal, credentials: 'same-origin', cache: 'no-store', redirect: 'error',
    headers: { 'X-Desktop-Generation': generation },
  });
  if (!response.ok) throw new Error('Desktop presentation unavailable');
  const session = await response.json();
  if (session?.role !== 'desktop' || session.stage !== 'runtime' || session.generation !== generation
    || !/^[A-Za-z0-9_-]{43}$/u.test(session.csrf_token)) throw new Error('Desktop presentation changed');
  return { 'X-Desktop-Generation': generation, 'X-Desktop-CSRF': session.csrf_token };
}

export function createWebAuthnApi(options: WebAuthnApiOptions = {}): WebAuthnApi {
  const request = options.fetch ?? globalThis.fetch.bind(globalThis);
  const getCsrfToken = options.getCsrfToken ?? csrfToken;
  const setCsrfToken = options.setCsrfToken ?? saveCsrfToken;
  const deadline = options.requestTimeoutMs ?? 8000;
  const state = async (signal?: AbortSignal) => {
    try { return await bounded(async (requestSignal) => {
    const response = await request('/api/v1/webauthn/session-state', {
      signal: requestSignal, credentials: 'same-origin', cache: 'no-store', redirect: 'error', headers: { Accept: 'application/json' },
    });
    if (response.status === 409) throw await refusal(response);
    if (response.status === 503 && await savedDataEntry(requestSignal, request) === 'authorization-expired')
      throw new WebAuthnStatusError('access', 503, 'expired');
    if (!response.ok) throw new WebAuthnStatusError(response.status === 401 ? 'session'
      : response.status === 403 ? 'forbidden' : response.status >= 500 ? 'unavailable' : 'invalid', response.status);
    let value: unknown;
    try { value = parseOnboardingJson(await response.text()); }
    catch { throw new WebAuthnStatusError('invalid'); }
    if (typeof value !== 'object' || value === null || Object.keys(value).length !== ('native_required' in value ? 4 : 3)
      || 'native_required' in value && value.native_required !== true
      || !('authenticated' in value) || !('enrolled' in value) || !('csrf_token' in value)
      || typeof value.authenticated !== 'boolean' || typeof value.enrolled !== 'boolean'
      || value.authenticated && !value.enrolled
      || (value.authenticated ? typeof value.csrf_token !== 'string' || !value.csrf_token : value.csrf_token !== null)) throw new WebAuthnStatusError('invalid');
    if (requestSignal.aborted) throw new DOMException('Operation ended', 'AbortError');
    setCsrfToken(value.csrf_token as string | null);
    return { enrolled: value.enrolled, authenticated: value.authenticated, ...('native_required' in value ? { nativeRequired: true as const } : {}) };
    }, signal, deadline); }
    catch (error) {
      if (signal?.aborted || error instanceof WebAuthnStatusError) throw error;
      throw new WebAuthnStatusError('network');
    }
  };

  const post = <ResponseBody>(path: string, body?: object, signal?: AbortSignal, timeout = deadline): Promise<ResponseBody> => bounded(async (requestSignal) => {
    const csrf = getCsrfToken();
    const native = path === '/login/windows-hello' || path === '/login/initial';
    const response = await request(`/api/v1/webauthn${path}`, {
      signal: requestSignal, credentials: 'same-origin', cache: 'no-store', redirect: 'error',
      headers: {
        Accept: 'application/json',
        ...(native ? await windowsHelloHeaders(requestSignal, request) : {}),
        ...(body ? { 'Content-Type': 'application/json' } : {}),
        ...(csrf ? { 'X-CSRF-Token': csrf } : {}),
      },
      method: 'POST',
      ...(body ? { body: JSON.stringify(body) } : {}),
    });
    if (!response.ok) {
      let reason: RequestRefused['reason'];
      if (path === '/login/windows-hello' && response.status === 409) {
        try {
          const refusal = parseOnboardingJson(await response.text());
          if (typeof refusal === 'object' && refusal !== null && 'detail' in refusal) {
            if (oneOf(HELLO_REFUSALS, refusal.detail)) reason = refusal.detail;
          }
        } catch { /* The status is enough to show the ordinary fallback. */ }
      }
      throw new RequestRefused(response.status, reason);
    }
    return parseOnboardingJson(await response.text()) as ResponseBody;
  }, signal, timeout);

  const acceptSession = (result: unknown) => {
    if (typeof result !== 'object' || result === null || Object.keys(result).length !== 1
      || !('csrf_token' in result) || typeof result.csrf_token !== 'string' || !result.csrf_token) {
      throw new Error('Sign-in response unavailable');
    }
    setCsrfToken(result.csrf_token);
  };

  const initial = async (signal?: AbortSignal): Promise<boolean> => {
    try {
      acceptSession(await post('/login/initial', undefined, signal));
      return true;
    } catch (error) {
      if (signal?.aborted || error instanceof RequestRefused && error.status < 500) return false;
      // The reply may be lost after the one-use session was issued.
      try { return (await state(signal)).authenticated; } catch { return false; }
    }
  };

  const login = async (signal?: AbortSignal, nativeOnly = false) => {
    let loginOptions: LoginOptions | { windows_hello: true };
    try { loginOptions = await post<LoginOptions | { windows_hello: true }>('/login/begin', undefined, signal); }
    catch { throw new LoginOutcomeError('begin'); }
    const native = 'windows_hello' in loginOptions && loginOptions.windows_hello === true;
    if (nativeOnly && !native) throw new LoginOutcomeError('begin');
    let assertion: ReturnType<typeof loginCredential> | undefined;
    if (!native) {
      try {
        assertion = await bounded(ceremonySignal => requestLocalAssertion(loginOptions as LoginOptions, ceremonySignal), signal, 120_000);
      } catch { throw new LoginOutcomeError('credential'); }
    }
    try {
      acceptSession(native ? await post('/login/windows-hello', undefined, signal, 125_000)
        : await post('/login/finish', assertion, signal));
    } catch (error) {
      if (signal?.aborted) throw new LoginOutcomeError('finish');
      if (error instanceof RequestRefused && error.status < 500) {
        throw new LoginOutcomeError('finish', false, error.reason);
      }
      // Finish can commit before its reply is lost. Reconcile once by read,
      // never replay the assertion or start another browser ceremony.
      let outcomeUnknown = false;
      try { if ((await state(signal)).authenticated) return; }
      catch { outcomeUnknown = true; }
      throw new LoginOutcomeError('finish', outcomeUnknown);
    }
  };

  // Reconnects after each end. A refused origin is permanent for this page.
  const watch = async (signal: AbortSignal, receive: (access: PushedAccess, checkpoint?: boolean) => void) => {
    let delay = 1000;
    while (!signal.aborted) {
      const opened = Date.now();
      let stagger = 0;
      try { await readAccessEvents(request, signal, receive); }
      catch (error) {
        if (error instanceof WebAuthnStatusError && error.kind === 'forbidden') return;
        if (error instanceof WebAuthnStatusError && error.status === 429 && !signal.aborted) {
          stagger = Math.random() * 500;
          receive('available', true);
        }
      }
      if (signal.aborted) return;
      invalidateSavedEntry();
      if (Date.now() - opened > 60_000) delay = 1000;
      await pause(delay + stagger, signal);
      delay = Math.min(delay * 2, 30_000);
    }
  };

  return {
    state,
    watch,
    initial,
    async enroll(signal) {
      const registrationOptions = await post<RegistrationOptions>('/registration/begin', undefined, signal);
      const credential = await bounded((ceremonySignal) => navigator.credentials.create({
        signal: ceremonySignal,
        publicKey: {
          ...registrationOptions,
          challenge: base64urlToArrayBuffer(registrationOptions.challenge),
          user: { ...registrationOptions.user, id: base64urlToArrayBuffer(registrationOptions.user.id) },
        },
      }), signal, 120_000) as PublicKeyCredential | null;
      if (credential === null) throw new Error('No passkey was created.');
      try {
        const result = await post<unknown>('/registration/finish', registrationCredential(credential), signal);
        if (!validateEnrollment(result)) {
          throw new Error('Passkey session was not confirmed.');
        }
        setCsrfToken((result as { csrf_token: string }).csrf_token);
      } catch {
        let enrolled: boolean | null = null;
        if (!signal?.aborted) {
          try {
            const status = await state(signal);
            if (status.authenticated) return;
            enrolled = status.enrolled;
          } catch { /* Preserve uncertainty; this read grants no authority. */ }
        }
        throw new EnrollmentOutcomeError(enrolled);
      }
    },
    login,
  };
}

export const webauthnApi = createWebAuthnApi();
