import { z } from 'zod';

import { startupCopy } from './startupCopy';

const state = z.enum(['starting', 'ready', 'unavailable']);
const responseSchema = z.object({ inbox: state, analytics: state });
type Store = keyof z.infer<typeof responseSchema>;
type Readiness = Record<Store, z.infer<typeof state> | 'checking'>;
const listeners = new Set<() => void>();
let current: Readiness | null = null;
let session: { onUnauthorized: () => void; binding?: string; verifying?: boolean; recoveringInbox?: boolean } | null = null;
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

function publish(next: Readiness | null) {
  // A repeated ready response still gives a waiting socket permission to retry.
  if (next?.inbox !== current?.inbox || next?.analytics !== current?.analytics) current = next;
  for (const listener of listeners) listener();
}

function cancelPoll() {
  poll?.abort();
  poll = null;
  if (timer !== null) clearTimeout(timer);
  timer = null;
}

function schedule() {
  const ms = attempt >= 32 ? 10000 : session?.recoveringInbox ? CHECK_INTERVAL_MS
    : [100, 250, 500, 1000][attempt] ?? 2000;
  attempt++;
  timer = setTimeout(check, Math.max(retryAt - Date.now(), Math.min(ms, ms * (0.95 + Math.random() / 10))));
}

async function check() {
  const owner = session;
  if (!owner || poll || bound) return;
  cancelPoll();
  const controller = new AbortController();
  const ownsPoll = () => session === owner && poll === controller && !controller.signal.aborted;
  poll = controller;
  let retry = true;
  timer = setTimeout(() => { cancelPoll(); schedule(); }, 2000);
  try {
    const response = await fetch('/api/v1/startup/readiness', {
      cache: 'no-store', credentials: 'same-origin', redirect: 'error', signal: controller.signal,
    });
    if (!ownsPoll()) return;
    if (response.status === 401 || (response.ok && owner.binding && response.headers.get('X-Bridge-Binding') !== owner.binding)) {
      cancelPoll();
      owner.onUnauthorized();
      return;
    }
    const delay = response.headers.get('Retry-After');
    if (delay) retryAt = (isNaN(+delay) ? Date.parse(delay) : Date.now() + +delay * 1000) || 0;
    if (response.ok) {
      const result = responseSchema.safeParse(await response.json());
      if (ownsPoll() && result.success) {
        retry = result.data.inbox !== 'ready' || (!owner.binding && result.data.analytics !== 'ready');
        if (result.data.inbox === 'ready') owner.recoveringInbox = false;
        publish(result.data);
      }
    }
  } catch {
    // A missed check says nothing about either store.
  } finally {
    if (ownsPoll()) {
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
  publish({ inbox: 'checking', analytics: 'checking' });
  void check();
  return () => {
    events.abort();
    if (session !== owner) return;
    session = null;
    cancelPoll();
    publish(null);
  };
}

export function acceptReadiness({ binding, ...stores }: Readiness & { binding: string }) {
  if (binding !== session?.binding) return false;
  bound = true;
  cancelPoll();
  attempt = 0;
  publish(stores);
  return true;
}

export function checkConnectionReadiness() {
  bound = false;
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
  if (!bound) {
    if (session && store === 'inbox') {
      session.recoveringInbox = true;
      attempt = 0;
    }
    schedule();
  }
}

function waitForReady(store: Store, signal?: AbortSignal | null, command = false) {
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
export function analyticsDeadline(expire: () => void, pause = true) {
  if (!pause || !current) {
    const timer = setTimeout(expire, 12_000);
    return () => clearTimeout(timer);
  }
  let timeout: ReturnType<typeof setTimeout> | undefined;
  let waiting: boolean | undefined;
  function sync() {
    const next = current !== null && current.analytics !== 'ready';
    if (next === waiting) return;
    waiting = next;
    clearTimeout(timeout);
    if (!waiting) timeout = setTimeout(expire, 12_000);
  }
  sync();
  const unsubscribe = subscribeReadiness(sync);
  return () => { clearTimeout(timeout); unsubscribe(); };
}
