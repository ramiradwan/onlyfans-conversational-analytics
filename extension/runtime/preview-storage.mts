import { deleteDatabase, extensionDatabaseNames } from './local-data.mts';

const DATABASE = 'ofca-preview';
const STORE = 'activity';
const ROW = 'current';
type Snapshot = { key: CryptoKey; iv: Uint8Array<ArrayBuffer>; ciphertext: ArrayBuffer };

// The worker serializes all access. Open only for a single request, keeping
// Web Crypto outside the transaction and no connection across deletion.
export class PreviewStorage {
  readonly indexedDb: IDBFactory;
  constructor(indexedDb: IDBFactory) {
    this.indexedDb = indexedDb;
  }

  async #exists() {
    return (await extensionDatabaseNames(this.indexedDb)).includes(DATABASE);
  }

  async #request<T>(mode: IDBTransactionMode, issue: (store: IDBObjectStore) => IDBRequest<T> | undefined) {
    const db = await new Promise<IDBDatabase>((resolve, reject) => {
      const open = this.indexedDb.open(DATABASE, 1);
      open.onupgradeneeded = () => open.result.createObjectStore(STORE);
      open.onsuccess = () => resolve(open.result);
      open.onerror = () => reject(open.error ?? new Error('Preview database unavailable'));
    });
    try {
      return await new Promise<T | undefined>((resolve, reject) => {
        const tx = db.transaction(STORE, mode, { durability: 'strict' });
        tx.onabort = () => reject(tx.error ?? new Error('Preview transaction aborted'));
        const request = issue(tx.objectStore(STORE));
        tx.oncomplete = () => resolve(request?.result);
      });
    } finally {
      db.close();
    }
  }

  async read(): Promise<unknown> {
    if (!await this.#exists()) return undefined;
    const row = await this.#request<Snapshot>('readonly', store => store.get(ROW));
    if (row === undefined) return undefined;
    if (row.key.extractable || row.key.algorithm.name !== 'AES-GCM') throw new Error('Invalid Preview key');
    const bytes = await crypto.subtle.decrypt({ name: 'AES-GCM', iv: row.iv }, row.key, row.ciphertext);
    return JSON.parse(new TextDecoder().decode(bytes));
  }

  async write(metrics: unknown, admitted = () => true) {
    const key = await crypto.subtle.generateKey({ name: 'AES-GCM', length: 256 }, false, ['encrypt', 'decrypt']);
    const iv = crypto.getRandomValues(new Uint8Array(12));
    const bytes = new TextEncoder().encode(JSON.stringify(metrics));
    const ciphertext = await crypto.subtle.encrypt({ name: 'AES-GCM', iv }, key, bytes);
    // Recheck admission after encryption, immediately before submitting the put.
    const result = await this.#request('readwrite', store =>
      admitted() ? store.put({ key, iv, ciphertext } satisfies Snapshot, ROW) : undefined);
    return result === ROW;
  }

  async clear() {
    if (!await this.#exists()) return;
    await deleteDatabase(this.indexedDb, DATABASE);
    if (await this.#exists()) throw new Error('preview_clear_failed');
  }
}
