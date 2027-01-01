import { closedInbox, startupText } from './startupCopy';
import type { Removals } from '../protocol';

export type Store = 'inbox' | 'findings' | 'analytics' | 'fan';
type Reported = Record<Exclude<Store, 'fan'>, 'starting' | 'ready' | 'unavailable' | 'checking'> & Removals & {
  retrying?: boolean; steps?: Partial<Record<Exclude<Store, 'fan'>, string>>;
};
/** `settled` is the number of removals when this page last had the findings ready. */
type Readiness = Reported & { fan: Reported['findings']; settled?: number };
const listeners = new Set<() => void>();
let current: Readiness | null = null;
let session: { onUnauthorized: () => void; binding?: string; verifying?: boolean } | null = null;

export function subscribeReadiness(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}
export function readiness() { return current; }

const versions = { metrics: 0, findings: 0 };
// The findings version of the last removal in a conversation. The empty name stands for every conversation.
const removals = new Map<string, number>();

/** A reader of some conversations passes them, so the removals in all others leave its version as it is. */
export function resultVersion(kind: keyof typeof versions, conversations?: readonly string[]) {
  return conversations ? Math.max(...['', ...conversations].map(id => removals.get(id) ?? 0)) : versions[kind];
}

// Invalidate synchronously, including when both edges pass between React renders.
export function onResultsRemoved(kind: keyof typeof versions, clear: (affected: (conversation: string) => boolean) => void,
  conversations?: () => readonly string[]) {
  let seen = versions[kind];
  return subscribeReadiness(() => {
    if (seen === versions[kind]) return;
    const previous = seen;
    seen = versions[kind];
    if (resultVersion(kind, conversations?.()) > previous) clear(id => resultVersion(kind, [id]) > previous);
  });
}

/** The conversations that lost messages after `known` removals, or undefined when they are not all named. */
export function removedAfter(known: number | undefined, { removals, removed_since = Infinity, removed = {} }: Removals) {
  if (known === removals) return {};
  if (known === undefined || known < removed_since) return undefined;
  return Object.fromEntries(Object.entries(removed).filter(([, count]) => count > known));
}

const behind = (older: Removals, newer: Removals) =>
  older.removals !== undefined && newer.removals !== undefined && older.removals < newer.removals;

// While only removals keep the findings away, and all are named, a fan's own report can be asked for. The service answers for each fan.
function withFan(reported: Reported): Readiness {
  const { findings, removals } = reported;
  const settled = findings === 'ready' ? removals : current?.settled;
  const removed = findings === 'starting' && settled !== removals && removedAfter(settled, reported);
  return { ...reported, settled, fan: removed ? 'ready' : findings };
}

function publish(next: Readiness | null) {
  const left = (store: Store) => current?.[store] === 'ready' && next?.[store] !== 'ready';
  // One program run counts every removal, also while a page has no connection, so the first state after a gap tells of them.
  const removal = current?.removals !== undefined && next && next.removals !== current.removals;
  const named = removal ? removedAfter(current?.removals, next) : {};
  const unnamed = left('fan') || !named;
  if (left('analytics') || removal) versions.metrics++;
  if (left('findings') || removal || unnamed) versions.findings++;
  if (unnamed) removals.clear();
  for (const id of unnamed ? [''] : Object.keys(named)) removals.set(id, versions.findings);
  if (JSON.stringify(next) !== JSON.stringify(current)) current = next;
  nameSteps();
  for (const listener of listeners) listener();
}

// The service names the startup work a store waits for, and the connection brings every change of it.
// The page says a name after 2 seconds of that work. A line stays for 1 second from when it was first
// said, so it can be read. It goes at once when its store is ready.
const STEP_AFTER_MS = 2000;
const STEP_HOLD_MS = 1000;
type Step = { step: string; since: number };
const waiting = ['inbox', 'findings', 'analytics'] as const;
const running: Partial<Record<typeof waiting[number], Step>> = {};
const said: Partial<Record<typeof waiting[number], Step>> = {};
const stepListeners = new Set<() => void>();
let stepTimer: ReturnType<typeof setTimeout> | undefined;

export function subscribeSteps(listener: () => void) {
  stepListeners.add(listener);
  return () => { stepListeners.delete(listener); };
}
export function namedStep(store: Store) { return said[store === 'fan' ? 'findings' : store]?.step; }

function nameSteps() {
  clearTimeout(stepTimer);
  const now = performance.now();
  let due = Infinity;
  let changed = false;
  for (const store of waiting) {
    const starting = current?.[store] === 'starting';
    const step = starting ? current?.steps?.[store] : undefined;
    if (step !== running[store]?.step) running[store] = step ? { step, since: now } : undefined;
    const run = running[store];
    const shown = said[store];
    let next: Step | undefined;
    if (run && shown?.step === run.step) next = shown;
    else if (run && now - run.since >= STEP_AFTER_MS) next = { step: run.step, since: now };
    else if (starting && shown && now - shown.since < STEP_HOLD_MS) next = shown;
    if (next && next.step !== run?.step) due = Math.min(due, next.since + STEP_HOLD_MS);
    else if (!next && run) due = Math.min(due, run.since + STEP_AFTER_MS);
    if (next !== shown) {
      said[store] = next;
      changed = true;
    }
  }
  stepTimer = due < Infinity ? setTimeout(nameSteps, Math.max(0, due - now)) : undefined;
  if (changed) for (const listener of stepListeners) listener();
}

export const currentBinding = () => session?.binding;

export function scoped(request: typeof fetch): typeof fetch {
  return async (url, init) => {
    const owner = session;
    if (!owner?.binding) return request(url, init);
    const headers = new Headers(init?.headers);
    headers.set('X-Bridge-Binding', owner.binding);
    const response = await request(url, { ...init, headers });
    if (owner !== session) throw new DOMException('Cancelled', 'AbortError');
    if (response.status === 401) owner.onUnauthorized();
    return response;
  };
}

export async function verifyBinding() {
  const owner = session;
  if (!owner?.binding || owner.verifying) return;
  owner.verifying = true;
  try {
    await scoped(fetch)('/api/v1/startup/readiness', { method: 'HEAD', cache: 'no-store', signal: AbortSignal.timeout(3000) });
  } catch { /* Retry on the next checkpoint. */ }
  finally { owner.verifying = false; }
}

export function startReadiness(onUnauthorized: () => void, binding?: string) {
  if (session) publish(null);
  const owner = { onUnauthorized, binding };
  session = owner;
  publish(withFan({ inbox: 'checking', findings: 'checking', analytics: 'checking' }));
  return () => {
    if (session !== owner) return;
    session = null;
    publish(null);
  };
}

type Pushed = Omit<Reported, 'analytics'> & { binding: string; analytics?: Reported['analytics'] };

/** Take a state from the connection. */
export function acceptReadiness({ binding, ...reported }: Pushed) {
  if (!current || binding !== session?.binding) return false;
  // A repeated state can be from before the removals that a list told of. The program sends the next one.
  if (behind(reported, current)) return false;
  // A state that is left out stays as it was, unless messages were removed since.
  const same = (current.removals ?? reported.removals) === reported.removals;
  publish(withFan({ ...reported, analytics: reported.analytics ?? (same ? current.analytics : 'starting') }));
  return true;
}

/** Take the removals before a list, which can come before the state that tells of them. */
export function acceptList({ removals, removed_since, removed }: Removals) {
  if (!current || !behind(current, { removals })) return;
  publish(withFan({ ...current, removals, removed_since, removed, findings: 'starting', analytics: 'starting' }));
}

/** Nothing is known about the work of the start until the connection is back. */
export function connectionLost() {
  if (current) publish({ ...current, steps: undefined });
}

// A route can be newer than the last state on the connection, which brings the next one.
export function recheck(store: Store, status: 'starting' | 'unavailable') {
  if (current && current[store] !== status) publish({ ...current, [store]: status });
}

export function waitForReady(store: Store, signal?: AbortSignal | null, command = false) {
  return new Promise<void>((resolve, reject) => {
    const finish = () => {
      const refused = command && current?.[store] === 'unavailable';
      if (current && !signal?.aborted && current[store] !== 'ready' && !refused) return;
      unsubscribe();
      signal?.removeEventListener('abort', finish);
      if (!current || signal?.aborted) reject(new DOMException('Cancelled', 'AbortError'));
      else if (refused) reject(new InboxCommandRefused('unavailable'));
      else resolve();
    };
    const unsubscribe = subscribeReadiness(finish);
    signal?.addEventListener('abort', finish, { once: true });
    finish();
  });
}

const answers = new WeakMap<AbortSignal, string>();
/** How the program answered the last read with this signal: its own code, else the HTTP status. Null without an answer. */
export const answerTo = (signal: AbortSignal) => answers.get(signal) ?? null;

export function recordAnswer(signal: AbortSignal, status: number, value: unknown) {
  const detail = value && typeof value === 'object' && 'detail' in value ? value.detail : null;
  const code = detail && typeof detail === 'object' && 'code' in detail ? detail.code : detail;
  answers.set(signal, !String(status).startsWith('2') && typeof code === 'string' && /^\w+$/.test(code) ? code : String(status));
}

export async function storeFailure(response: Response, mode: 'read' | 'savedAnalytics' | 'command', signal?: AbortSignal | null) {
  const reader = response.clone().body?.getReader();
  if (!reader) return;
  let stopped = false;
  const stop = () => {
    stopped = true;
    void reader.cancel().catch(() => undefined);
    void response.body?.cancel().catch(() => undefined);
  };
  const deadline = setTimeout(stop, 2000);
  signal?.addEventListener('abort', stop, { once: true });
  try {
    let size = 0;
    let text = '';
    const decoder = new TextDecoder();
    while (true) {
      const chunk = await reader.read();
      if (stopped) return;
      if (chunk.done) break;
      size += chunk.value.length;
      if (size > 4096) return;
      text += decoder.decode(chunk.value, { stream: true });
    }
    const detail = JSON.parse(text + decoder.decode())?.detail;
    const code = typeof detail === 'string' ? detail : detail?.code;
    if (signal) recordAnswer(signal, response.status, { detail });
    if (mode === 'savedAnalytics' && detail?.availability === 'building') return 'starting';
    if (mode === 'savedAnalytics' && detail?.availability === 'error') return 'unavailable';
    if (code === 'starting' && (mode !== 'command' || detail === 'starting')) return 'starting';
    if (['storage_unavailable', 'projection_unavailable', 'analytics_projection_storage_unavailable'].includes(code)) {
      return 'unavailable';
    }
  } catch {
    // The client owns all other responses, including malformed errors.
  } finally {
    clearTimeout(deadline);
    signal?.removeEventListener('abort', stop);
    void reader.cancel().catch(() => undefined);
  }
}

export class InboxCommandRefused extends Error {
  constructor(readonly reason: 'starting' | 'unavailable') {
    super(reason === 'unavailable' ? startupText(closedInbox) : 'The change was not confirmed.');
  }
}

// Only an explicit pre-admission refusal allows one more attempt.
export async function inboxCommand<T>(request: typeof fetch, attempt: (send: typeof fetch) => Promise<T>,
  signal?: AbortSignal, checkArchive?: () => Promise<void>): Promise<T> {
  const owner = session;
  const checkOwner = () => {
    signal?.throwIfAborted();
    if (!checkArchive && session !== owner) throw new DOMException('Cancelled', 'AbortError');
  };
  const send: typeof fetch = async (url, init) => {
    checkOwner();
    // Preparing request headers can yield to a newer readiness check.
    while (!checkArchive && owner && current?.inbox !== 'ready') {
      await waitForReady('inbox', init?.signal, true);
      checkOwner();
    }
    const response = await scoped(request)(url, init);
    if (response.status !== 503) return response;
    const failure = await storeFailure(response, 'command', init?.signal);
    checkOwner();
    if (!failure) return response;
    void response.body?.cancel().catch(() => undefined);
    const reason = !checkArchive && current?.inbox === 'unavailable' ? 'unavailable' : failure;
    if (!checkArchive) recheck('inbox', reason);
    throw new InboxCommandRefused(reason);
  };
  const run = async () => {
    checkOwner();
    if (checkArchive) await checkArchive();
    else if (owner && current?.inbox !== 'ready') await waitForReady('inbox', signal, true);
    checkOwner();
    return attempt(send);
  };
  try {
    return await run();
  } catch (error) {
    if (!(error instanceof InboxCommandRefused) || error.reason !== 'starting' || (!owner && !checkArchive)) throw error;
    return run();
  }
}

declare const followed: unique symbol;
/** `ResultRead.run` hands out this signal, so a read that takes one can't go past the shared rule for failures. */
export type ReadSignal = AbortSignal & { readonly [followed]: true };
/** For a read that follows a press, or whose own surface tells how it failed. */
export const ownRead = (signal?: AbortSignal) => signal as ReadSignal | undefined;

export async function readStoreData(store: Store, request: typeof fetch, url: string | URL,
  init: RequestInit & { signal: ReadSignal | undefined }, checkAccess = false) {
  const owner = session;
  const { signal } = init;
  if (!owner) return request(url, init);
  for (;;) {
    if (!checkAccess && current?.[store] !== 'ready') await waitForReady(store, signal);
    checkAccess = false;
    if (session !== owner || signal?.aborted) throw new DOMException('Cancelled', 'AbortError');
    if (signal) answers.delete(signal);
    const response = await scoped(request)(url, init);
    if (signal) answers.set(signal, String(response.status));
    const reason = !response.ok && !signal?.aborted && await storeFailure(response, 'read', signal);
    const failure = response.status === 503 && reason;
    if (session !== owner) throw new DOMException('Cancelled', 'AbortError');
    if (!failure || signal?.aborted) return response;
    void response.body?.cancel().catch(() => undefined);
    recheck(store, failure);
  }
}

// A read gets its normal deadline when it can run again.
export function analyticsDeadline(expire: () => void, store: Store | null = 'analytics') {
  if (!store || !current) {
    const timer = setTimeout(expire, 12_000);
    return () => clearTimeout(timer);
  }
  let timeout: ReturnType<typeof setTimeout> | undefined;
  let waiting: boolean | undefined;
  function sync() {
    const next = current !== null && current[store!] !== 'ready';
    if (next === waiting) return;
    waiting = next;
    clearTimeout(timeout);
    if (!waiting) timeout = setTimeout(expire, 12_000);
  }
  sync();
  const unsubscribe = subscribeReadiness(sync);
  return () => { clearTimeout(timeout); unsubscribe(); };
}
