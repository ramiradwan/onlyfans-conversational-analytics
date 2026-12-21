import { isCaptureCommand, isControlId, type CaptureCommand } from '../contracts/capture-control.mts';
import { createCompanionSession, type SessionOptions } from './companion-noise-session.mts';
import { key32 } from './pairing-contract.mts';
import { createFragmentReceiver, fragmentMessage } from './companion-fragments.mts';
import type { BrowserTaskControl, BrowserTaskEnd, BrowserTaskWaiting, BrowserTaskWaitingEnd }
  from '../../shared/browser-tasks/wire.mts';
import { END_CONTROL, WAITING_CONTROL, WAITING_END_CONTROL, isBrowserTaskControl, isBrowserTaskEnd,
  isBrowserTaskWaiting, isBrowserTaskWaitingEnd } from '../../shared/browser-tasks/wire.mts';

export class CompanionChannelError extends Error {
  readonly code;
  constructor(code = 'companion_session_refused') { super(code); this.code = code; }
}
// Only a connection error before open establishes that this endpoint was
// unavailable. A timeout, cancellation or rejected session cannot prove that.
export class CompanionOfflineError extends CompanionChannelError {}
const refused = () => new CompanionChannelError();
const MAX_BUFFERED = 128 * 1024;
const actions = ['capture.pause', 'capture.resume', 'companion.revoked',
  'browser.open.setup', 'browser.open.access', 'browser.open.history', 'browser.open.creator'] as const;
export const SESSION_CONTROLS = Object.freeze(new Set<string>(actions));
type Action = typeof actions[number];
function isAction(value: unknown): value is Action {
  return typeof value === 'string' && SESSION_CONTROLS.has(value);
}

export type TaskEnd = Pick<BrowserTaskEnd, 'task_id' | 'admission_generation'>;
export type TaskWaiting = Pick<BrowserTaskWaiting, 'operation_id' | 'expires_at'>
  | Pick<BrowserTaskWaitingEnd, 'operation_id'>;
export type SessionControl =
  | { id: string; action: Action }
  | Pick<BrowserTaskControl, 'id' | 'action' | 'payload'>
  | { id: string; action: typeof END_CONTROL; end: TaskEnd }
  | { id: string; action: typeof WAITING_CONTROL | typeof WAITING_END_CONTROL; waiting: TaskWaiting }
  | { id: string; action: 'capture.control'; payload: CaptureCommand };

function parseControl(document: Record<string, unknown>, endControl: boolean, waitingControl: boolean): SessionControl {
  const { action, id, payload } = document;
  if (action === 'browser.task') {
    if (!isBrowserTaskControl(document)) throw refused();
    return { id: document.id, action, payload: document.payload };
  }
  if (action === END_CONTROL) {
    // Brain may replay ends only after this channel advertised them.
    if (!endControl || !isBrowserTaskEnd(document)) throw refused();
    const end = { task_id: document.task_id, admission_generation: document.admission_generation };
    return { id: document.id, action, end };
  }
  if (action === WAITING_CONTROL || action === WAITING_END_CONTROL) {
    if (!waitingControl || !(isBrowserTaskWaiting(document) || isBrowserTaskWaitingEnd(document))) throw refused();
    const waiting = { operation_id: document.operation_id,
      ...(document.action === WAITING_CONTROL ? { expires_at: document.expires_at } : {}) };
    return { id: document.id, action, waiting };
  }
  if (action === 'capture.control') {
    if (Object.keys(document).length !== 4 || !isControlId(id) || !isCaptureCommand(payload)) throw refused();
    return { id, action, payload };
  }
  if (Object.keys(document).length !== 3 || typeof id !== 'string'
    || !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/u.test(id)
    || !isAction(action)) throw refused();
  return { id, action };
}

export interface CallControls {
  signal?: AbortSignal | undefined;
  assertCurrent?: () => void;
}
type SocketFactory = (url: string) => WebSocket;
interface SocketOptions {
  webSocketFactory?: SocketFactory | undefined;
  signal?: AbortSignal | undefined;
  text?: boolean;
}
interface ChannelOptions extends SessionOptions {
  url: string;
  webSocketFactory?: SocketFactory | undefined;
}
interface Waiter<T> {
  resolve(value: T): void;
  reject(error: Error): void;
}
type Frame = Uint8Array | string;
export type CompanionChannel = Awaited<ReturnType<typeof openCompanionChannel>>;
export type LoopbackSocket = Awaited<ReturnType<typeof openLoopbackSocket>>;

const CLOSE_REASONS = new Set([
  'pairing_account_refused', 'pairing_generation_refused', 'pairing_grant_refused',
  'pairing_key_refused', 'pairing_message_invalid', 'pairing_nonce_refused',
  'pairing_proof_refused', 'pairing_state_refused', 'pairing_storage_refused',
  'session_refused', 'wrong_role', 'validation_failed', 'unsupported_version',
  'pre_handshake', 'unauthorized', 'identity_conflict',
  'companion_session_closed', 'companion_session_refused', 'heartbeat_lease_expired',
  'session_timeout', 'credential_unavailable', 'credential_store_failed',
  'agent_stopped', 'malformed_json', 'invalid_frame', 'session_expected', 'duplicate_session',
  'internal_error', 'companion_recovery_backoff',
]);
const LOCAL_CLOSE_REASONS = new Map([
  ['Session establishment timed out', 'session_timeout'],
  ['Agent reconnect credential unavailable', 'credential_unavailable'],
  ['Agent reconnect credential could not be stored', 'credential_store_failed'],
  ['Agent stopped', 'agent_stopped'],
  ['Malformed JSON from Brain', 'malformed_json'],
  ['Invalid protocol frame from Brain', 'invalid_frame'],
  ['Expected agent.session', 'session_expected'],
  ['Duplicate agent.session', 'duplicate_session'],
  ['Session identity conflict', 'identity_conflict'],
]);

export function safeCompanionChannelDiagnostic(value: unknown) {
  if (value == null) return null;
  const object = typeof value === 'object' ? value : {};
  const cause = 'cause' in object ? object.cause : null;
  const count = (value: unknown) => typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? value : null;
  return {
    cause: typeof cause === 'string' && ['rpc_capacity', 'send_capacity', 'rpc_backlog', 'caller_aborted', 'rpc_timeout',
      'send_failed', 'receive_failed', 'wire_closed', 'local_close', 'closed'].includes(cause) ? cause : 'other',
    pendingRpcs: count('pendingRpcs' in object && object.pendingRpcs),
    abandonedRpcs: count('abandonedRpcs' in object && object.abandonedRpcs),
    queuedSends: count('queuedSends' in object && object.queuedSends),
  };
}

export function safeCompanionCloseReason(reason: unknown) {
  if (typeof reason !== 'string') return reason == null ? null : 'other';
  if (reason === 'Agent heartbeat lease expired') return 'heartbeat_lease_expired';
  return LOCAL_CLOSE_REASONS.get(reason) ?? (CLOSE_REASONS.has(reason) ? reason : 'other');
}

export async function openLoopbackSocket(url: string, { webSocketFactory = (value) => new WebSocket(value), signal, text = false }: SocketOptions = {}) {
  const socket = webSocketFactory(url);
  socket.binaryType = 'arraybuffer';
  let pending: Waiter<Frame> | null = null, stopped = false;
  let closeReason: string | null = null, closeCode: number | null = null;
  const queue: Frame[] = [];
  const listeners = new Set<() => void>();
  let openedResolve: () => void, openedReject: (error: Error) => void;
  const opened = new Promise<void>((resolve, reject) => { openedResolve = resolve; openedReject = reject; });
  const close = () => {
    if (stopped) return;
    stopped = true;
    signal?.removeEventListener('abort', close);
    clearTimeout(openTimer);
    openedReject(refused());
    pending?.reject(refused());
    pending = null;
    queue.length = 0;
    try { socket.close(4008, 'companion_session_closed'); } catch {}
    for (const listener of listeners) listener();
  };
  const openTimer = setTimeout(close, 10_000);
  socket.onopen = () => { clearTimeout(openTimer); openedResolve(); };
  socket.onerror = () => {
    // Once opened has settled, a subsequent rejection has no effect.
    openedReject(new CompanionOfflineError());
    close();
  };
  // Keeps the peer's refusal code when the peer ends the connection first.
  socket.onclose = (event) => {
    if (!stopped && Number.isInteger(event?.code)) closeCode = event.code;
    if (!stopped) closeReason = safeCompanionCloseReason(event?.reason);
    close();
  };
  socket.onmessage = ({ data }: MessageEvent<unknown>) => {
    if (stopped) return;
    let value;
    if (text) {
      if (typeof data !== 'string' || !data.isWellFormed() || new TextEncoder().encode(data).length > 36_864) return close();
      value = data;
    } else {
      if (!(data instanceof ArrayBuffer) || data.byteLength < 1 || data.byteLength > 36_864) return close();
      value = new Uint8Array(data);
    }
    if (pending) { const waiter = pending; pending = null; waiter.resolve(value); }
    else if (queue.length < 4) queue.push(value);
    else close();
  };
  signal?.addEventListener('abort', close, { once: true });
  if (signal?.aborted) close();
  await opened;
  return Object.freeze({
    get closed() { return stopped; },
    get closeReason() { return closeReason; },
    get closeCode() { return closeCode; },
    close,
    onClose(listener: () => void) { listeners.add(listener); return () => listeners.delete(listener); },
    async send(value: Frame, deadline = performance.now() + 10_000) {
      while (!stopped && socket.bufferedAmount > MAX_BUFFERED) {
        if (performance.now() >= deadline) { close(); throw refused(); }
        await new Promise((resolve) => setTimeout(resolve, 10));
      }
      if (stopped || signal?.aborted || socket.readyState !== 1 || performance.now() >= deadline) throw refused();
      socket.send(value);
    },
    async receive(timeoutMs = 10_000) {
      if (stopped || pending) throw refused();
      const queued = queue.shift();
      if (queued !== undefined) return queued;
      let timer: number | undefined;
      try {
        return await new Promise<Frame>((resolve, reject) => {
          pending = { resolve, reject };
          timer = setTimeout(() => { close(); reject(refused()); }, timeoutMs);
        });
      } finally { clearTimeout(timer); }
    },
  });
}

export async function openCompanionChannel({ url, store, SnowSession, accountId, requestId, trust, signal, webSocketFactory, clock }: ChannelOptions) {
  const wire = await openLoopbackSocket(url, { signal, webSocketFactory });
  let opened: Awaited<ReturnType<typeof createCompanionSession>> | undefined;
  try {
    const session = await createCompanionSession({ store, SnowSession, accountId, requestId, trust, signal, clock, onClose: () => wire.close() });
    opened = session;
    wire.onClose(() => session.close());
    const first = session.writeHandshake();
    const selected = new Uint8Array(first.length + 32);
    selected.set(key32(session.pairingId)); selected.set(first, 32);
    await wire.send(selected);
    session.readHandshake(await wire.receive(2_000));
    await wire.send(session.writeConfirmation());
    session.readConfirmation(await wire.receive(2_000));
    const identity = await session.authorize(await wire.receive(2_000));
    const pending = new Map<string, Waiter<unknown>>();
    const abandoned = new Map<string, { timer: number; deadline: number }>();
    let rotationId: string | null = null;
    const discardAbandoned = (id: string) => {
      clearTimeout(abandoned.get(id)?.timer);
      abandoned.delete(id);
      if (rotationId === id) rotationId = null;
    };
    const observers = new Set<(message: Record<string, unknown>) => void>();
    const controlObservers = new Set<(message: SessionControl) => void>();
    const closedObservers = new Set<() => void>();
    const fragments = createFragmentReceiver();
    let sending = Promise.resolve(), queued = 0, rotationQueued = 0, stopped = false;
    let closeDiagnostic: ReturnType<typeof safeCompanionChannelDiagnostic> = null;
    const diagnostic = (cause: string) => safeCompanionChannelDiagnostic({ cause,
      pendingRpcs: pending.size, abandonedRpcs: abandoned.size, queuedSends: queued + rotationQueued });
    const failure = (cause: string) => Object.assign(refused(), { diagnostic: diagnostic(cause) });
    function close(cause = wire.closed ? 'wire_closed' : 'local_close') {
      if (stopped) return;
      closeDiagnostic = diagnostic(cause);
      stopped = true;
      fragments.clear();
      session.close(); wire.close();
      for (const item of pending.values()) item.reject(Object.assign(refused(), { diagnostic: closeDiagnostic }));
      pending.clear();
      for (const id of abandoned.keys()) discardAbandoned(id);
      for (const listener of closedObservers) listener();
    }
    wire.onClose(close);
    const send = (document: unknown, rotation = false) => {
      if (stopped || (rotation ? rotationQueued >= 1 : queued >= 8)) {
        close('send_capacity');
        return Promise.reject(Object.assign(refused(), { diagnostic: closeDiagnostic }));
      }
      if (rotation) rotationQueued++;
      else queued++;
      const deadline = performance.now() + 10_000;
      const operation = sending.then(async () => {
        for (const frame of fragmentMessage(document)) {
          if (stopped || signal?.aborted) throw refused();
          await wire.send(session.seal(frame), deadline);
        }
      });
      sending = operation.catch(() => { close('send_failed'); });
      return operation.finally(() => { if (rotation) rotationQueued--; else queued--; });
    };
    let endControl = false;
    // Brain may replay ends before it answers, so the end control is accepted
    // from the moment the advertisement is sent. An older Brain never sends one.
    async function advertiseBrowserTasks(taskPurposes: readonly string[] = []) {
      endControl = true;
      try {
        await rpc('agent.browser-task.capabilities', { controls: [END_CONTROL], task_purposes: [...taskPurposes] });
        return true;
      } catch {
        endControl = false;
        return false;
      }
    }
    let waitingControl = false;
    // An older Brain answers this method as unknown and never sends a waiting control.
    async function advertiseBrowserTaskWaiting() {
      waitingControl = true;
      try {
        await rpc('agent.browser-task.waiting', {});
        return true;
      } catch {
        waitingControl = false;
        return false;
      }
    }
    async function rpc(method: string, params: unknown = {}, controls: CallControls = {}) {
      const rotation = method === 'agent.storage.rotate';
      const ordinaryPending = pending.size - Number(rotationId !== null && pending.has(rotationId));
      const ordinaryTotal = ordinaryPending + abandoned.size - Number(rotationId !== null && abandoned.has(rotationId));
      const atCapacity = rotation ? rotationId !== null : ordinaryPending >= 8;
      const atBacklog = !rotation && ordinaryTotal >= 64;
      if (stopped || atCapacity || atBacklog || controls.signal?.aborted) {
        throw failure(stopped ? 'closed' : atCapacity ? 'rpc_capacity'
          : atBacklog ? 'rpc_backlog' : 'caller_aborted');
      }
      controls.assertCurrent?.();
      const id = crypto.randomUUID();
      if (rotation) rotationId = id;
      const deadline = performance.now() + 10_000;
      const timer = setTimeout(() => {
        if (abandoned.has(id)) { discardAbandoned(id); return; }
        close('rpc_timeout');
      }, 10_000);
      let abort: (() => void) | undefined;
      const result = new Promise((resolve, reject) => {
        pending.set(id, { resolve, reject });
        abort = () => {
          if (!pending.delete(id)) return;
          abandoned.set(id, { timer, deadline });
          reject(failure('caller_aborted'));
        };
        controls.signal?.addEventListener('abort', abort, { once: true });
      });
      void result.catch(() => undefined);
      try {
        const [, value] = await Promise.all([send({ type: 'rpc.request', id, method, params }, rotation), result]);
        controls.signal?.throwIfAborted(); controls.assertCurrent?.();
        return value;
      } finally {
        if (!abandoned.has(id)) clearTimeout(timer);
        if (abort) controls.signal?.removeEventListener('abort', abort);
        pending.delete(id);
        if (rotationId === id && !abandoned.has(id)) rotationId = null;
      }
    }
    void (async () => {
      try {
        while (!stopped) {
          const document = fragments.receive(session.open(await wire.receive(fragments.remainingMs ?? 900_000)));
          if (document === null) continue;
          if (document.type === 'rpc.response') {
            const keys = Object.keys(document);
            const success = keys.length === 3 && keys.includes('result');
            const failure = keys.length === 3 && keys.includes('error') && typeof document.error === 'string' && /^[a-z_]{1,64}$/u.test(document.error);
            if (typeof document.id !== 'string' || (!success && !failure)) throw refused();
            const discarded = abandoned.get(document.id);
            if (discarded) {
              const expired = performance.now() >= discarded.deadline;
              discardAbandoned(document.id);
              if (expired) throw refused();
              continue;
            }
            const item = pending.get(document.id);
            if (!item) throw refused();
            pending.delete(document.id);
            if (failure && typeof document.error === 'string') item.reject(new CompanionChannelError(document.error));
            else item.resolve(document.result);
          } else if (document.type === 'session.control') {
            const control = parseControl(document, endControl, waitingControl);
            for (const listener of controlObservers) listener(control);
          } else {
            if (document.protocol_version !== '2' || observers.size !== 1) throw refused();
            for (const listener of observers) listener(document);
          }
        }
      } catch { close('receive_failed'); }
    })();
    return Object.freeze({
      identity: Object.freeze({ ...identity, pairing_id: session.pairingId }),
      get closed() { return stopped; },
      get closeReason() { return wire.closeReason; },
      get closeCode() { return wire.closeCode; },
      get closeDiagnostic() { return safeCompanionChannelDiagnostic(closeDiagnostic); },
      rpc, send: (document: unknown) => send(document), close, advertiseBrowserTasks, advertiseBrowserTaskWaiting,
      get endControl() { return endControl; },
      get waitingControl() { return waitingControl; },
      onMessage(listener: (message: Record<string, unknown>) => void) { if (observers.size) throw refused(); observers.add(listener); return () => observers.delete(listener); },
      onControl(listener: (message: SessionControl) => void) { controlObservers.add(listener); return () => controlObservers.delete(listener); },
      onClose(listener: () => void) { closedObservers.add(listener); return () => closedObservers.delete(listener); },
    });
  } catch {
    opened?.close(); wire.close(); throw refused();
  }
}
