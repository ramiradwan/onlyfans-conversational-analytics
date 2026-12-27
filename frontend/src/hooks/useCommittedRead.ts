import { useLayoutEffect, useRef, useState } from 'react';

import { bridgeTransportStore, isAway, type BridgeTransportStore } from '../store/transportStore';

export function limitPassiveRead(request: AbortController, expired: () => void) {
  const timer = setTimeout(() => { request.abort(); expired(); }, 8000);
  const cancel = () => clearTimeout(timer);
  request.signal.addEventListener('abort', cancel, { once: true });
  return cancel;
}

type Read = (signal: AbortSignal) => Promise<(() => void) | undefined>;

export function useCommittedRead(source: object, read: Read, failed: () => void) {
  const callbacks = useRef({ read, failed });
  useLayoutEffect(() => { callbacks.current = { read, failed }; });
  const [entry] = useState(() => createCommittedRead(signal => callbacks.current.read(signal), () => callbacks.current.failed()));
  useLayoutEffect(entry.subscribe, [entry, source]);
  return entry;
}

type State = ReturnType<typeof bridgeTransportStore.getState>;
export interface Checkpoints {
  getState(): Pick<State, 'session' | 'connection' | 'bindingRevision'> & Partial<Pick<State, 'companion' | 'creatorAccountId' | 'storage'>>;
  subscribe(listener: () => void): () => void;
}

/**
 * With `checkpoints`, this follows the state of text analysis, else the saved pairing. The message after a failure repeats the read.
 * A lost connection ends the read, and it starts again when the program is back.
 */
export function createCommittedRead(read: Read, failed: () => void, checkpoints?: Checkpoints) {
  const transport = checkpoints ?? bridgeTransportStore;
  const headOf = ({ storage, companion }: ReturnType<Checkpoints['getState']>) => checkpoints ? storage && { message: storage, revision: storage.text_analysis }
    : companion && { message: companion, revision: companion.revision };
  let flight: AbortController | null = null;
  let dirty = false, blocked = false, mounted = false;
  let version = 0;
  let applied: number | string | undefined;
  let state: ReturnType<Checkpoints['getState']> = transport.getState();
  const drain = async () => {
    if (!mounted || blocked || flight || !dirty || isAway(state)) return;
    dirty = false;
    const request = flight = new AbortController();
    const target = headOf(state)?.revision;
    const generation = version;
    const cancel = limitPassiveRead(request, () => {
      flight = null;
      applied = undefined;
      failed();
      void drain();
    });
    try {
      const apply = await read(request.signal);
      if (!request.signal.aborted && generation === version) {
        apply?.();
        applied = target;
      }
    } catch {
      if (!request.signal.aborted && generation === version) { applied = undefined; failed(); }
    } finally {
      cancel();
      if (flight === request) { flight = null; void drain(); }
    }
  };
  const stop = () => { flight?.abort(); flight = null; };
  const refresh = () => { version++; dirty = true; void drain(); };
  const observe = () => {
    const previous = state;
    state = transport.getState();
    if (isAway(state)) {
      if (flight) { dirty = true; stop(); }
      return;
    }
    if (previous.session !== state.session || previous.bindingRevision !== state.bindingRevision) {
      const interrupted = (flight || dirty) && state.session?.binding;
      applied = undefined;
      stop();
      if (state.session && (checkpoints ? state.session.binding && state.bindingRevision !== previous.bindingRevision : state.companion || interrupted)) refresh();
      return;
    }
    const head = headOf(state), last = headOf(previous);
    if (head && head.message !== last?.message && head.revision !== applied &&
      (!flight || head.revision !== last?.revision)) refresh();
  };
  return {
    refresh,
    restart() { stop(); refresh(); },
    pause() { blocked = true; if (flight) { dirty = true; stop(); } },
    resume() { blocked = false; void drain(); },
    subscribe() {
      mounted = true;
      const unsubscribe = transport.subscribe(observe);
      state = transport.getState();
      refresh();
      return () => { mounted = false; unsubscribe(); stop(); };
    },
  };
}

export function useSettingsRead(store: BridgeTransportStore, key: 'history' | 'vault', source: object,
  enabled: boolean, busy: boolean, read: (signal: AbortSignal) => Promise<boolean>, expired: () => void) {
  const receive = useRef({ read, expired });
  const blocked = useRef(busy);
  const reconcile = useRef<(() => void) | null>(null);
  useLayoutEffect(() => { receive.current = { read, expired }; });
  useLayoutEffect(() => {
    blocked.current = busy;
    reconcile.current?.();
  }, [busy]);
  useLayoutEffect(() => {
    if (!enabled) return;
    let last = store.getState();
    let applied = false;
    let active: AbortController | null = null;
    const sync = () => {
      const current = store.getState();
      if (blocked.current || isAway(current)) {
        active?.abort();
        applied = false;
        return;
      }
      const changed = current.session !== last.session || current.creatorAccountId !== last.creatorAccountId
        || current.storage?.[key] !== last.storage?.[key];
      const repair = current.storage !== last.storage;
      last = current;
      if (active && !changed && (applied || !repair)) return;
      active?.abort();
      const request = active = new AbortController();
      applied = true;
      const cancel = limitPassiveRead(request, () => { applied = false; receive.current.expired(); });
      void receive.current.read(request.signal).then(done => {
        if (!request.signal.aborted) applied = done;
      }).finally(cancel);
    };
    const stop = store.subscribe(sync);
    reconcile.current = sync;
    sync();
    return () => { reconcile.current = null; stop(); active?.abort(); };
  }, [store, source, key, enabled]);
}
