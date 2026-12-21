import type { PageStatus } from './envelopes.mts';
import type { DropReason } from './delivery-queue.mts';
import { isRecord } from '../contracts/values.mts';

export interface QueueDrops {
  document: string;
  expired: number;
  rejected: number;
}

type Report = 'ofca.capture.state.changed' | 'ofca.capture.queue.changed';
interface Notification { timer: ReturnType<typeof setTimeout> | null; pending: boolean }

// Reinjection can replace the bridge or queue without replacing the document.
const dropsKey = Symbol.for('ofca.capture.queue.drops');
const pageKey = Symbol.for('ofca.capture.page-state');
type DocumentReports = {
  [dropsKey]?: { counts: QueueDrops; reporting: boolean };
  [pageKey]?: { signature: string | null; notifications: Partial<Record<Report, Notification>> };
};

export function installContentReports() {
  const documentState: typeof globalThis & DocumentReports = globalThis;
  const drops = documentState[dropsKey] ??= {
    counts: { document: globalThis.crypto?.randomUUID?.() ?? 'document', expired: 0, rejected: 0 },
    reporting: false,
  };
  if (!drops.reporting && chrome.runtime?.onMessage) {
    drops.reporting = true;
    chrome.runtime.onMessage.addListener((request: unknown, _sender, respond) => {
      if (isRecord(request) && request.type === 'ofca.capture.queue.status') respond({ ...drops.counts });
    });
  }
  const page = documentState[pageKey] ??= { signature: null, notifications: {} };
  function notifyWorker(type: Report) {
    const state = page.notifications[type] ??= { timer: null, pending: false };
    const send = () => {
      try { void chrome.runtime.sendMessage({ type })?.catch(() => {}); } catch { /* The worker may have retired. */ }
      state.timer = setTimeout(() => {
        state.timer = null;
        if (!state.pending) return;
        state.pending = false;
        send();
      }, 1_000);
    };
    if (state.timer !== null) {
      state.pending = true;
      return;
    }
    send();
  }

  return {
    observePageStatus(status: PageStatus) {
      const signature = JSON.stringify([status.mode, status.active, status.forwarding, status.ws2_socket_open]);
      if (page.signature !== null && page.signature !== signature) notifyWorker('ofca.capture.state.changed');
      page.signature = signature;
    },
    reportDrop(reason: DropReason) {
      drops.counts[reason]++;
      notifyWorker('ofca.capture.queue.changed');
    },
  };
}
