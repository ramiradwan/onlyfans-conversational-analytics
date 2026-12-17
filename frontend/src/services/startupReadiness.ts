import { z } from 'zod';

import { startupCopy } from './startupCopy';

const state = z.enum(['starting', 'ready', 'unavailable']);
const responseSchema = z.object({ inbox: state, analytics: state });
type Store = keyof z.infer<typeof responseSchema>;
type Readiness = Record<Store, z.infer<typeof state> | 'checking'>;
const listeners = new Set<() => void>();
let current: Readiness | null = null;
let session: { onUnauthorized: () => void } | null = null;
let poll: AbortController | null = null;
let timer: ReturnType<typeof setTimeout> | null = null;
// Leave room for the browser to dispatch the timer within a second.
export const CHECK_INTERVAL_MS = 800;
let lastSocketCheck = -Infinity;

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
  lastSocketCheck = -Infinity;
}

// Count from the start of each check, including a stalled connection or body.
function schedule(delay = CHECK_INTERVAL_MS) {
  timer = setTimeout(() => {
    poll?.abort();
    void check();
  }, delay);
}

async function check() {
  timer = null;
  const owner = session;
  if (!owner) return;
  const controller = new AbortController();
  const ownsPoll = () => session === owner && poll === controller && !controller.signal.aborted;
  poll = controller;
  schedule();
  try {
    const response = await fetch('/api/v1/startup/readiness', {
      cache: 'no-store', credentials: 'same-origin', redirect: 'error', signal: controller.signal,
    });
    if (!ownsPoll()) return;
    if (response.status === 401) {
      cancelPoll();
      owner.onUnauthorized();
      return;
    }
    if (response.ok) {
      const result = responseSchema.safeParse(await response.json());
      if (ownsPoll() && result.success) {
        if (result.data.inbox === 'ready' && result.data.analytics === 'ready' && timer !== null) {
          clearTimeout(timer);
          timer = null;
        }
        publish(result.data);
      }
    }
  } catch {
    // A missed check says nothing about either store.
  } finally {
    if (poll === controller) poll = null;
  }
}

export function startReadiness(onUnauthorized: () => void) {
  cancelPoll();
  if (session) publish(null);
  const owner = { onUnauthorized };
  session = owner;
  publish({ inbox: 'checking', analytics: 'checking' });
  void check();
  return () => {
    if (session !== owner) return;
    session = null;
    cancelPoll();
    publish(null);
  };
}

// An opaque socket close is a reason to check, not a change in store state.
export function checkConnectionReadiness() {
  if (current?.inbox !== 'ready' || poll) return;
  // A fast sequence of refused upgrades must not create a tight request loop.
  const now = performance.now();
  const remaining = lastSocketCheck + CHECK_INTERVAL_MS - now;
  if (remaining > 0 && timer !== null) return;
  if (timer !== null) clearTimeout(timer);
  lastSocketCheck = now + Math.max(remaining, 0);
  if (remaining > 0) schedule(remaining);
  else void check();
}

// A route can be newer than a readiness check already in flight.
export function recheck(store: Store, status: 'starting' | 'unavailable') {
  if (!current || current[store] === status) return;
  cancelPoll();
  publish({ ...current, [store]: status });
  schedule();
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
    const response = await request(url, init);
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
    const response = await request(url, init);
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
