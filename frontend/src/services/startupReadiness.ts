import { z } from 'zod';

import { startupCopy } from './startupCopy';

const state = z.enum(['starting', 'ready', 'unavailable']);
const responseSchema = z.object({ inbox: state, findings: state, analytics: state.optional(), removals: z.number().optional(),
  steps: z.object({ inbox: z.string(), findings: z.string(), analytics: z.string() }).partial().optional() });
export type Store = 'inbox' | 'findings' | 'analytics' | 'fan';
type Reported = Record<Exclude<Store, 'fan'>, z.infer<typeof state> | 'checking'> & {
  removals?: number; removed?: Record<string, number>; steps?: Partial<Record<Exclude<Store, 'fan'>, string>>;
};
type Readiness = Reported & { fan: Reported['findings'] };
const listeners = new Set<() => void>();
let current: Readiness | null = null;
let session: { onUnauthorized: () => void; binding?: string; verifying?: boolean } | null = null;
let poll: AbortController | null = null;
let timer: ReturnType<typeof setTimeout> | null = null;
export const CHECK_INTERVAL_MS = 800;
let attempt = 0;
let lastClose = -Infinity;
let bound = false;
let retryAt = 0;

export function subscribeReadiness(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}
export function readiness() { return current; }

type Heads = { metrics: string; findings: string };
let beforeDisconnect: Heads | undefined;
const versions = { metrics: 0, findings: 0 };
// The findings version of the last removal in a conversation. The empty name stands for every conversation.
const removals = new Map<string, number>();

/** A reader of some conversations passes them, so the removals in all others leave its version as it is. */
export function resultVersion(kind: keyof Heads, conversations?: readonly string[]) {
  return conversations ? Math.max(...['', ...conversations].map(id => removals.get(id) ?? 0)) : versions[kind];
}

// Invalidate synchronously, including when both edges pass between React renders.
export function onResultsRemoved(kind: keyof Heads, clear: () => void, conversations?: () => readonly string[]) {
  let seen = versions[kind];
  return subscribeReadiness(() => {
    if (seen === versions[kind]) return;
    const removed = resultVersion(kind, conversations?.()) > seen;
    seen = versions[kind];
    if (removed) clear();
  });
}

// While the removals are all named, a fan's own report can be asked for. The service answers for each fan.
function withFan({ removed, ...reported }: Reported): Readiness {
  return reported.findings === 'starting' && removed ? { ...reported, removed, fan: 'ready' } : { ...reported, fan: reported.findings };
}

function publish(next: Readiness | null, markers?: Heads, asked?: number) {
  const left = (store: Store) => current?.[store] === 'ready' && next?.[store] !== 'ready';
  const gap = (kind: keyof Heads) => beforeDisconnect && markers && beforeDisconnect[kind] !== markers[kind];
  const named = Object.entries(next?.removed ?? {}).filter(([id, count]) => current?.removed?.[id] !== count);
  // The service counts every removal. Without names, a new count can concern any conversation.
  const removal = current?.removals !== undefined && next && next.removals !== current.removals;
  const unnamed = left('fan') || gap('findings') || removal && !next.removed;
  if (left('analytics') || gap('metrics') || removal) versions.metrics++;
  if (left('findings') || unnamed || named.length) versions.findings++;
  if (unnamed) removals.clear();
  for (const id of unnamed ? [''] : named.map(([id]) => id)) removals.set(id, versions.findings);
  if (markers || !next) beforeDisconnect = undefined;
  // A repeated ready response still gives a waiting socket permission to retry.
  if (JSON.stringify(next) !== JSON.stringify(current)) current = next;
  nameSteps(asked);
  for (const listener of listeners) listener();
}

// The service names the startup work a store waits for. The page says a name only while the work is known
// to run: on an answer that still has it after 2 seconds of it, or at 2 seconds on the connection, which
// brings every change. A line stays for 1 second from when it was first said, so it can be read. It goes at
// once when its store is ready, and forgetSteps takes every line back when nothing is known any more.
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

/**
 * `asked` is the time at which the service was asked what runs, when it has just answered. A frame on the
 * connection is asked now. An answer can be late, so a step is first named by the time of the question.
 * Between the answers of a poll nothing new is known.
 */
function nameSteps(asked?: number) {
  clearTimeout(stepTimer);
  const now = performance.now();
  let due = Infinity;
  let changed = false;
  for (const store of waiting) {
    const starting = current?.[store] === 'starting';
    if (asked !== undefined || !starting) {
      const step = starting ? current?.steps?.[store] : undefined;
      if (step !== running[store]?.step) running[store] = step ? { step, since: now } : undefined;
    }
    const run = running[store];
    const shown = said[store];
    let next: Step | undefined;
    if (run && shown?.step === run.step) next = shown;
    else if (run && asked !== undefined && asked - run.since >= STEP_AFTER_MS) next = { step: run.step, since: now };
    else if (starting && shown && now - shown.since < STEP_HOLD_MS) next = shown;
    if (next && next.step !== run?.step) due = Math.min(due, next.since + STEP_HOLD_MS);
    else if (!next && run && bound) due = Math.min(due, run.since + STEP_AFTER_MS);
    if (next !== shown) {
      said[store] = next;
      changed = true;
    }
  }
  stepTimer = due < Infinity ? setTimeout(() => nameSteps(bound ? performance.now() : undefined), Math.max(0, due - now)) : undefined;
  if (changed) for (const listener of stepListeners) listener();
}

// A lost connection or a failed check leaves nothing known about the work.
export function forgetSteps() {
  clearTimeout(stepTimer);
  stepTimer = undefined;
  const changed = waiting.some(store => said[store]);
  for (const store of waiting) running[store] = said[store] = undefined;
  if (changed) for (const listener of stepListeners) listener();
}

function cancelPoll() {
  poll?.abort();
  poll = null;
  if (timer !== null) clearTimeout(timer);
  timer = null;
}

function schedule() {
  // A long pause would show the inbox later than it opens.
  const opening = current?.inbox !== 'ready';
  const ms = attempt >= (opening ? 100 : 32) ? 10000
    : [100, 250, 500, opening ? 500 : 1000][attempt] ?? (opening ? 500 : 2000);
  attempt++;
  timer = setTimeout(check, Math.max(retryAt - Date.now(), Math.min(ms, ms * (0.95 + Math.random() / 10))));
}

async function check() {
  const owner = session;
  if (!owner || poll || (bound && ![current?.findings, current?.fan, current?.analytics].includes('starting'))) return;
  cancelPoll();
  const controller = new AbortController();
  const ownsPoll = () => session === owner && poll === controller && !controller.signal.aborted;
  poll = controller;
  let retry = true;
  let answered = false;
  const asked = performance.now();
  // What the connection brought stays known when a check beside it fails.
  timer = setTimeout(() => { cancelPoll(); if (!bound) forgetSteps(); schedule(); }, 2000);
  try {
    // The inbox opens the connection, which brings the state of the analysis when that takes longer to tell.
    const response = await fetch('/api/v1/startup/readiness' + (owner.binding && !bound ? '?opening=true' : ''), {
      cache: 'no-store', credentials: 'same-origin', redirect: 'error', signal: controller.signal,
    });
    if (!ownsPoll()) return;
    if (response.status === 401 || (response.ok && owner.binding && response.headers.get('X-Bridge-Binding') !== owner.binding)) {
      cancelPoll();
      forgetSteps();
      owner.onUnauthorized();
      return;
    }
    const delay = response.headers.get('Retry-After');
    if (delay) retryAt = (isNaN(+delay) ? Date.parse(delay) : Date.now() + +delay * 1000) || 0;
    if (response.ok) {
      const result = responseSchema.safeParse(await response.json());
      if (ownsPoll() && result.success && current) {
        retry = result.data.inbox !== 'ready' || (!owner.binding && result.data.analytics !== 'ready')
          || (bound && result.data.analytics === 'starting');
        // Only the socket names removals, so its count and names stay together.
        answered = true;
        // A state that is left out stays as it was, unless messages were removed since.
        const same = (current.removals ?? result.data.removals) === result.data.removals;
        publish(withFan({ ...result.data, analytics: result.data.analytics ?? (same ? current.analytics : 'starting'),
          ...bound && { removals: current.removals, removed: current.removed } }), undefined, asked);
      }
    }
  } catch {
    // A missed check says nothing about either store.
  } finally {
    if (ownsPoll()) {
      if (!answered && !bound) forgetSteps();
      if (timer !== null) clearTimeout(timer);
      timer = poll = null;
      if (retry) schedule();
    }
  }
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
  cancelPoll();
  if (session) publish(null);
  const owner = { onUnauthorized, binding };
  session = owner;
  bound = false;
  retryAt = attempt = 0;
  lastClose = -Infinity;
  const events = new AbortController();
  const wake = () => {
    if (owner === session && !document.hidden && timer !== null && Date.now() >= retryAt) void check();
  };
  for (const name of ['online', 'visibilitychange', 'native-ready']) {
    (name === 'visibilitychange' ? document : window).addEventListener(name, wake, { signal: events.signal });
  }
  publish(withFan({ inbox: 'checking', findings: 'checking', analytics: 'checking' }));
  void check();
  return () => {
    events.abort();
    if (session !== owner) return;
    session = null;
    cancelPoll();
    publish(null);
  };
}

export function acceptReadiness({ binding, ...reported }: Reported & { binding: string }, markers?: Heads) {
  if (binding !== session?.binding) return false;
  bound = true;
  cancelPoll();
  attempt = 0;
  // A removal can hide in the gap until the markers are compared, so no name counts before that.
  if (beforeDisconnect) delete reported.removed;
  if (beforeDisconnect && reported.findings === 'ready') markers ??= { metrics: '', findings: '' };
  publish(withFan(reported), markers, performance.now());
  return true;
}

export function checkConnectionReadiness(publications?: Heads) {
  // A connected page sees every removal. Only a gap needs a marker comparison.
  beforeDisconnect = publications ?? beforeDisconnect;
  bound = false;
  forgetSteps();
  if (poll || timer !== null) return;
  const since = Date.now() - lastClose;
  lastClose = Date.now();
  if (since > 10000) attempt = 0;
  if (since > 10000 && retryAt <= Date.now()) void check();
  else schedule();
}

// A route can be newer than a readiness check already in flight.
export function recheck(store: Store, status: 'starting' | 'unavailable') {
  if (!current || current[store] === status) return;
  cancelPoll();
  publish({ ...current, [store]: status });
  // A refusal can arrive after the socket has already delivered its last
  // ready frame. Give the next frame priority, then verify readiness directly.
  if (bound && store !== 'inbox' && status === 'starting') {
    timer = setTimeout(check, Math.max(2000, retryAt - Date.now()));
  } else if (!bound) {
    if (session && store === 'inbox') attempt = 0;
    schedule();
  }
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
    super(reason === 'unavailable' ? startupCopy.inbox.unavailable : 'The change was not confirmed.');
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

export async function readStoreData(store: Store, request: typeof fetch, url: string | URL, init: RequestInit, checkAccess = false) {
  const owner = session;
  if (!owner) return request(url, init);
  for (;;) {
    if (!checkAccess && current?.[store] !== 'ready') await waitForReady(store, init.signal);
    checkAccess = false;
    if (session !== owner || init.signal?.aborted) throw new DOMException('Cancelled', 'AbortError');
    const response = await scoped(request)(url, init);
    const failure = response.status === 503 && !init.signal?.aborted && await storeFailure(response, 'read', init.signal);
    if (session !== owner) throw new DOMException('Cancelled', 'AbortError');
    if (!failure || init.signal?.aborted) return response;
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
