import type { Failure } from './startupCopy';
import type { BridgeTransportState, BridgeTransportStore } from '../store/transportStore';

type Transport = { getState(): Partial<Pick<BridgeTransportState, 'storage'>> } & Partial<Pick<BridgeTransportStore, 'subscribe'>>;

export function notifyAnalysis() {
  if (!window.BroadcastChannel) return;
  const channel = new window.BroadcastChannel('report-access');
  channel.postMessage(null);
  channel.close();
}

/** A missing answer or a fault can pass by itself. A refusal ends with a change that the program announces. */
function canPass(failure: unknown) {
  const status = (failure as { status?: unknown } | null)?.status;
  return typeof status !== 'number' || status < 400 || status >= 500 || [408, 425, 429].includes(status);
}

export function analysisFailure(missing: Failure['missing'], next?: number): Failure {
  return { missing, recovery: next ? 'repeats' : 'invalid', next };
}

/** Reads on return to the page, after an action in another window and when the program says that the state changed. */
export function followAnalysis(read: () => Promise<void>, blocked: () => boolean, transport?: Transport) {
  let dirty = false, running = false, stopped = false, delay = 1000;
  let retry: ReturnType<typeof setTimeout> | undefined;
  const drain = async () => {
    if (stopped || running || !dirty || blocked()) return;
    dirty = false;
    running = true;
    try { await read(); }
    finally { running = false; void drain(); }
  };
  const refresh = () => { dirty = true; void drain(); };
  const channel = window.BroadcastChannel && new window.BroadcastChannel('report-access');
  if (channel) channel.onmessage = refresh;
  let known = transport?.getState().storage?.text_analysis;
  const changed = (next?: string) => {
    if (!next || next === known) return;
    known = next;
    refresh();
  };
  const unsubscribe = transport?.subscribe?.(() => changed(transport.getState().storage?.text_analysis));
  const visible = () => { if (!document.hidden) refresh(); };
  window.addEventListener('focus', refresh);
  window.addEventListener('pageshow', refresh);
  document.addEventListener('visibilitychange', visible);
  /** Reads after a pause, also when an action left its outcome open. */
  const later = () => {
    clearTimeout(retry);
    if (stopped) return;
    const pause = delay + Math.random() * 500;
    retry = setTimeout(refresh, pause);
    delay = Math.min(delay * 2, 30_000);
    return Date.now() + pause;
  };
  return { refresh, drain, changed, later, notify: () => channel?.postMessage(null),
  /** Every read reports what failed in it, because nothing else announces that a missing answer would come now. */
  settled(...failures: unknown[]) {
    if (failures.some(canPass)) return later();
    clearTimeout(retry);
    delay = 1000;
  }, stop() {
    stopped = true;
    clearTimeout(retry);
    channel?.close();
    unsubscribe?.();
    window.removeEventListener('focus', refresh);
    window.removeEventListener('pageshow', refresh);
    document.removeEventListener('visibilitychange', visible);
  } };
}
