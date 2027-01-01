import { createStore } from 'zustand';

export type ConnectionPhase = 'connected' | 'grace' | 'interrupted';
/** How long something can be missing before the page shows that it is. */
export const CONNECTION_GRACE_MS = 3000;

export function createConnectionGrace() {
  let deadline: number | null = null;
  let since: number | null = null;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let phase: ConnectionPhase = 'connected';
  const listeners = new Set<() => void>();
  const emit = (next: ConnectionPhase) => {
    if (phase === next) return;
    phase = next;
    listeners.forEach((listener) => listener());
  };
  const clear = () => { if (timer !== null) clearTimeout(timer); timer = null; };
  return {
    observe(connected: boolean, transient: boolean) {
      if (connected || !transient) { clear(); deadline = null; emit('connected'); return; }
      if (deadline !== null) return;
      since = Date.now();
      deadline = performance.now() + CONNECTION_GRACE_MS;
      emit('grace');
      const finish = () => {
        const remaining = (deadline ?? 0) - performance.now();
        if (remaining > 0) { timer = setTimeout(finish, remaining); return; }
        timer = null;
        emit('interrupted');
      };
      timer = setTimeout(finish, CONNECTION_GRACE_MS);
    },
    getSnapshot: () => phase,
    /** When the connection was lost, in milliseconds since 1970. */
    since: () => since,
    subscribe(listener: () => void) { listeners.add(listener); return () => { listeners.delete(listener); }; },
    dispose() { clear(); deadline = null; emit('connected'); },
  };
}

export const connectionGrace = createConnectionGrace();
/** When the next attempt to connect is due. */
export const nextConnection = createStore<number | null>(() => null);
