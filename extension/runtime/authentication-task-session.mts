import type { Admission, BrowserTaskOwner } from './browser-task-owner.mts';
import type { Payload } from '../../shared/browser-tasks/wire.mts';
import type { AuthView, BrowserAuth } from './browser-auth.mts';
import { SerialExecutor } from './operation-scope.mts';

export type AuthenticationTaskSession = ReturnType<typeof createAuthenticationTaskSession>;

/** Read/notify lifetime for one admitted auth task; never launches a window. */
export function createAuthenticationTaskSession({ owner, context, authentication, payload,
  authorize, publish, signal, deadline, now = Date.now, changed = null, onClose = () => {} }: {
  owner: BrowserTaskOwner; context: Admission; authentication: BrowserAuth; payload: Payload;
  authorize: () => Promise<unknown> | void; publish: (view: AuthView) => Promise<void> | void;
  signal: AbortSignal; deadline: number; now?: () => number; changed?: (() => void) | null;
  onClose?: (reason: string) => void;
}) {
  if (!Number.isFinite(deadline) || deadline <= now() || deadline - now() > 1800000) throw Error('task_expired');
  const serial = new SerialExecutor();
  let closed = false, encoded: string | null = null, unsubscribe: () => void = () => {};
  const close = (reason = 'closed') => {
    if (closed) return;
    closed = true; clearTimeout(timer); unsubscribe();
    signal.removeEventListener('abort', abort);
    void Promise.resolve(owner.release?.(context)).catch(() => undefined);
    onClose(reason);
  };
  const abort = () => close();
  const refresh = () => {
    return serial.run(async () => {
      if (closed || deadline <= now()) return;
      await authorize();
      const state = await authentication.read(payload);
      if (closed || deadline <= now()) return;
      await authorize();
      if (closed || deadline <= now()) return;
      const next = JSON.stringify(state);
      if (next === encoded) return;
      await publish(state);
      if (!closed) encoded = next;
    });
  };
  unsubscribe = authentication.subscribe(changed ?? (() => { void refresh().catch(() => undefined); }));
  const timer = setTimeout(() => close('expired'), deadline - now());
  signal.addEventListener('abort', abort, { once: true });
  if (signal.aborted) close();
  return Object.freeze({ refresh, invalidate() { encoded = null; }, close });
}
