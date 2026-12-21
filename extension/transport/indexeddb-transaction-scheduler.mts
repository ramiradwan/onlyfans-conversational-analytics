import type { RawTransaction } from './read-only-indexeddb-ingestion-storage.mts';

interface PendingRequest {
  dispatch: () => void;
  reject: (error: unknown) => void;
}

const KEEPALIVE_KEY = '__ofca_native_transaction_keepalive__';

/**
 * WebCrypto completion can run outside an IndexedDB request task. Chromium 132
 * requires new IDB requests to enter during an active request callback, even when
 * another request keeps the transaction alive. Dispatch them from that callback.
 */
export function scheduleIndexedDbRequests(transaction: IDBTransaction, storeName: string | undefined, handle: RawTransaction) {
  if (storeName === undefined) throw new Error('An IndexedDB transaction requires at least one object store');
  if (typeof transaction.addEventListener !== 'function') {
    // The test adapter supplies its own explicit asynchronous transaction hold.
    return { handle, stop() {} };
  }
  let stopped = false;
  const pending: PendingRequest[] = [];
  const rejectPending = (error: unknown) => {
    for (const item of pending.splice(0)) item.reject(error);
  };
  const abort = () => {
    stopped = true;
    rejectPending(transaction.error ?? new Error('IndexedDB transaction was aborted'));
  };
  transaction.addEventListener('abort', abort, { once: true });
  const pump = () => {
    if (stopped) return;
    let request: IDBRequest<unknown>;
    try { request = transaction.objectStore(storeName).get(KEEPALIVE_KEY); }
    catch (error) { stopped = true; rejectPending(error); return; }
    request.onerror = () => {
      stopped = true;
      rejectPending(request.error ?? new Error('IndexedDB transaction keepalive failed'));
    };
    request.onsuccess = () => {
      const ready = pending.splice(0);
      for (const item of ready) item.dispatch();
      pump();
    };
  };
  pump();
  function schedule<T>(operation: () => Promise<T>): Promise<T> {
    return new Promise<T>((resolve, reject) => {
      if (stopped) { reject(new Error('IndexedDB transaction handle is no longer active')); return; }
      pending.push({
        reject,
        dispatch() {
          try { resolve(operation()); }
          catch (error) { reject(error instanceof Error ? error : new Error('IndexedDB request failed')); }
        },
      });
    });
  }

  const scheduled: RawTransaction = {
    get: (...args) => schedule(() => handle.get(...args)),
    getAll: (...args) => schedule(() => handle.getAll(...args)),
    getAllKeys: (...args) => schedule(() => handle.getAllKeys(...args)),
    getAllKeysFromIndex: (...args) => schedule(() => handle.getAllKeysFromIndex(...args)),
    getPage: (...args) => schedule(() => handle.getPage(...args)),
    getPageFromIndex: (...args) => schedule(() => handle.getPageFromIndex(...args)),
    put: (...args) => schedule(() => handle.put(...args)),
    delete: (...args) => schedule(() => handle.delete(...args)),
    clear: (...args) => schedule(() => handle.clear(...args)),
  };

  return {
    handle: Object.freeze(scheduled),
    stop() {
      stopped = true;
      transaction.removeEventListener('abort', abort);
      rejectPending(new Error('IndexedDB transaction handle is no longer active'));
    },
  };
}
