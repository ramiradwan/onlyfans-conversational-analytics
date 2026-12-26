import { limitPassiveRead } from './useCommittedRead';
import type { EngineAcquisitionApi, EngineStatus } from '../api/engineAcquisition';
import { bridgeTransportStore, isAway } from '../store/transportStore';

type Receive = (value: EngineStatus | null) => void;
const watches = new WeakMap<EngineAcquisitionApi, ReturnType<typeof observe>>();

function observe(api: EngineAcquisitionApi) {
  const readers = new Set<Receive>();
  const controller = new AbortController();
  const { signal } = controller;
  let timer: ReturnType<typeof setTimeout>;
  let due = 0, version = 0, writing = false;
  let request: AbortController | null = null;
  let flight: Promise<void> | null = null;
  let latest: EngineStatus | null = null;
  function schedule(delay: number) {
    clearTimeout(timer);
    timer = setTimeout(() => { void check(); }, delay);
  }
  const away = () => isAway(bridgeTransportStore.getState());
  function publish(value: EngineStatus | null) {
    // The return of the connection reads again.
    if (!value && away()) return;
    latest = value;
    readers.forEach(receive => receive(value));
    due = Date.now() + 1000;
    schedule(!value || value.in_flight ? 1000 : 5000);
  }
  function check() {
    if (signal.aborted || writing || flight || away()) return flight;
    clearTimeout(timer);
    const start = version;
    const attempt = request = new AbortController();
    const cancel = limitPassiveRead(attempt, () => {
      flight = null;
      if (!writing && start === version) publish(null);
    });
    flight = api.status(attempt.signal).catch(() => null).then(value => {
      if (attempt.signal.aborted || writing) return;
      if (version === start) publish(value);
      else schedule(Math.max(0, due - Date.now()));
    }).finally(() => { cancel(); if (attempt === request) flight = null; });
    return flight;
  }
  function resume() {
    if (document.hidden || writing || flight) return;
    if (Date.now() >= due) void check();
    else schedule(due - Date.now());
  }
  let checkpoint = bridgeTransportStore.getState().companion;
  const unsubscribe = bridgeTransportStore.subscribe(() => {
    const next = bridgeTransportStore.getState().companion;
    if (next && next !== checkpoint) resume();
    checkpoint = next;
  });
  window.addEventListener('focus', resume, { signal });
  window.addEventListener('pageshow', resume, { signal });
  document.addEventListener('visibilitychange', resume, { signal });
  return {
    check,
    begin() { version++; writing = true; request?.abort(); flight = null; clearTimeout(timer); },
    settle(value?: EngineStatus) {
      writing = false;
      if (signal.aborted) return;
      if (value) publish(value);
      else schedule(1000);
    },
    subscribe(receive: Receive) {
      readers.add(receive);
      if (readers.size === 1) void check();
      else if (latest) receive(latest);
      return () => {
        readers.delete(receive);
        if (readers.size) return;
        watches.delete(api);
        clearTimeout(timer);
        request?.abort();
        controller.abort();
        unsubscribe();
      };
    },
  };
}

export function watchEngine(api: EngineAcquisitionApi, receive: Receive) {
  const watch = watches.get(api) ?? observe(api);
  watches.set(api, watch);
  return { ...watch, stop: watch.subscribe(receive) };
}
