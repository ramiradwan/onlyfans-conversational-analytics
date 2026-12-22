import type { BridgeTransportStore } from '../store/transportStore';

type Transport = Pick<BridgeTransportStore, 'getState'> & Partial<Pick<BridgeTransportStore, 'subscribe'>>;

export function notifyAnalysis() {
  if (!window.BroadcastChannel) return;
  const channel = new window.BroadcastChannel('report-access');
  channel.postMessage(null);
  channel.close();
}

export function followAnalysis(read: () => Promise<void>, blocked: () => boolean, transport?: Transport) {
  let dirty = false, running = false, stopped = false;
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
  let previous = transport?.getState().companion;
  const unsubscribe = transport?.subscribe?.(() => {
    const next = transport.getState().companion;
    if (previous !== next && next) refresh();
    previous = next;
  });
  const visible = () => { if (!document.hidden) refresh(); };
  window.addEventListener('focus', refresh);
  window.addEventListener('pageshow', refresh);
  document.addEventListener('visibilitychange', visible);
  return { refresh, drain, notify: () => channel?.postMessage(null), stop() {
    stopped = true;
    channel?.close();
    unsubscribe?.();
    window.removeEventListener('focus', refresh);
    window.removeEventListener('pageshow', refresh);
    document.removeEventListener('visibilitychange', visible);
  } };
}
