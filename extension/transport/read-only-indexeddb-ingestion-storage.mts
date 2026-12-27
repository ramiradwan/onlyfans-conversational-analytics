import {
  COVERAGE_SOURCE_SEQUENCE_INDEX,
  INGESTION_STORES,
} from './read-only-durable-outbox.mts';
import type { IngestionRows, IngestionStorage, TransactionGuard } from './ingestion-types.mts';
import {
  ENCRYPTION_KEY_CHECK_STORE,
  SWEPT_PENDING_STORE,
  createEncryptedIndexedDbStorage,
} from './encrypted-indexeddb-storage.mts';
import { scheduleIndexedDbRequests } from './indexeddb-transaction-scheduler.mts';

export const LEGACY_INGESTION_DATABASE_NAME_PREFIX = 'conversation-analytics-read-only-account-v1';
export const INGESTION_DATABASE_NAME_PREFIX = 'conversation-analytics-read-only-encrypted-account-v1';
export const INGESTION_DATABASE_VERSION = 7;

export type Protection = 'hmac' | 'clear' | 'history-job';
export interface StoreSpec {
  primaryField: string | null;
  primaryProtection: Protection;
  indexes: Readonly<Record<string, Protection>>;
}
export type Schema = Readonly<Record<string, StoreSpec>>;
type StoreLayout<Rows> = {
  [S in keyof Rows]: StoreSpec & {
    primaryField: S extends 'meta' ? null : keyof Rows[S] & string;
  };
};
type KeyRangeFactory = Pick<typeof IDBKeyRange, 'lowerBound'>;
export type DatabaseFactory = Pick<IDBFactory, 'open' | 'databases'> & { keyRangeFactory?: KeyRangeFactory };
export type RawTransaction = ReturnType<typeof transactionHandle>;
export type RawStorage = ReturnType<typeof createRawStorage>;
type NativeTransaction = IDBTransaction & { __ofca_hold_for_async_work?: () => () => void };
type StorageMode = 'readonly' | 'readwrite';

export interface StorageOptions {
  creatorAccountId?: string;
  installationId?: string;
  databaseName?: string | null;
  cryptoApi?: Crypto;
  keyRangeFactory?: KeyRangeFactory;
  encryptionKey?: string | Uint8Array | ArrayBuffer;
  transactionKeepAlive?: boolean;
  onPendingExpiry?: (expiresAt: number) => void;
}

export type AccountStorage<Rows extends IngestionRows = IngestionRows> =
  IngestionStorage<Rows> & { readonly databaseName: Promise<string> };

// One layout drives both the on-disk schema and the encryption adapter.
export const STORE_SPECS = Object.freeze({
  [INGESTION_STORES.meta]: Object.freeze({
    primaryField: null,
    primaryProtection: 'hmac',
    indexes: Object.freeze({}),
  }),
  [INGESTION_STORES.outbox]: Object.freeze({
    primaryField: 'source_seq',
    primaryProtection: 'clear',
    indexes: Object.freeze({}),
  }),
  [INGESTION_STORES.pendingBodies]: Object.freeze({
    primaryField: 'source_seq',
    primaryProtection: 'clear',
    indexes: Object.freeze({ expires_at: 'clear', message_id: 'hmac', chat_id: 'hmac' }),
  }),
  [INGESTION_STORES.chats]: Object.freeze({
    primaryField: 'chat_id',
    primaryProtection: 'hmac',
    indexes: Object.freeze({}),
  }),
  [INGESTION_STORES.messages]: Object.freeze({
    primaryField: 'message_id',
    primaryProtection: 'hmac',
    indexes: Object.freeze({ chat_id: 'hmac' }),
  }),
  [INGESTION_STORES.coverageEvidence]: Object.freeze({
    primaryField: 'evidence_key',
    primaryProtection: 'hmac',
    indexes: Object.freeze({ [COVERAGE_SOURCE_SEQUENCE_INDEX]: 'clear' }),
  }),
  [INGESTION_STORES.historyJobs]: Object.freeze({
    primaryField: 'job_id',
    primaryProtection: 'history-job',
    indexes: Object.freeze({}),
  }),
  [INGESTION_STORES.deliveryReceipts]: Object.freeze({
    primaryField: 'delivery_id',
    primaryProtection: 'hmac',
    indexes: Object.freeze({ expires_at: 'clear' }),
  }),
  [INGESTION_STORES.config]: Object.freeze({
    primaryField: 'key',
    primaryProtection: 'hmac',
    indexes: Object.freeze({}),
  }),
  [INGESTION_STORES.snapshotManifests]: Object.freeze({
    primaryField: 'snapshot_id',
    primaryProtection: 'hmac',
    indexes: Object.freeze({}),
  }),
  [INGESTION_STORES.snapshotChunks]: Object.freeze({
    primaryField: 'key',
    primaryProtection: 'hmac',
    indexes: Object.freeze({}),
  }),
  [INGESTION_STORES.recoveryGaps]: Object.freeze({
    primaryField: 'chat_id',
    primaryProtection: 'hmac',
    indexes: Object.freeze({}),
  }),
  [INGESTION_STORES.confirmedChats]: Object.freeze({
    primaryField: 'chat_id',
    primaryProtection: 'hmac',
    indexes: Object.freeze({}),
  }),
  [INGESTION_STORES.credentials]: Object.freeze({
    primaryField: 'key',
    primaryProtection: 'hmac',
    indexes: Object.freeze({}),
  }),
} satisfies StoreLayout<IngestionRows>);

export async function partitionName(
  prefix: string, creatorAccountId: string | undefined, installationId: string | undefined, cryptoApi = globalThis.crypto,
) {
  if (typeof creatorAccountId !== 'string' || creatorAccountId.length === 0) {
    throw new Error('creatorAccountId is required for account-partitioned IndexedDB');
  }
  if (typeof installationId !== 'string' || installationId.length === 0) {
    throw new Error('Authenticated Brain installation is required for account-partitioned IndexedDB');
  }
  if (!cryptoApi?.subtle) throw new Error('Web Crypto is required for account partitioning');
  const digest = await cryptoApi.subtle.digest(
    'SHA-256',
    new TextEncoder().encode(JSON.stringify([installationId, creatorAccountId])),
  );
  const hash = [...new Uint8Array(digest)]
    .map((value) => value.toString(16).padStart(2, '0'))
    .join('');
  return `${prefix}-${hash}`;
}

export function accountDatabaseName(creatorAccountId: string, installationId: string, cryptoApi = globalThis.crypto) {
  return partitionName(INGESTION_DATABASE_NAME_PREFIX, creatorAccountId, installationId, cryptoApi);
}

function requestResult<T>(request: IDBRequest<T>) {
  return new Promise<T>((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error ?? new Error('IndexedDB request failed'));
  });
}

function incompatibleStorage() {
  return Object.assign(new Error('Incompatible extension data. A clean profile is required.'), {
    code: 'incompatible_ingestion_storage',
  });
}

function openDatabase(indexedDb: DatabaseFactory, databaseName: string, schema: Schema): Promise<IDBDatabase>;
function openDatabase(indexedDb: DatabaseFactory, databaseName: string): Promise<IDBDatabase | null>;
function openDatabase(indexedDb: DatabaseFactory, databaseName: string, schema?: Schema) {
  return new Promise<IDBDatabase | null>((resolve, reject) => {
    const request = indexedDb.open(databaseName, INGESTION_DATABASE_VERSION);
    let settled = false;

    request.onupgradeneeded = (event) => {
      // Earlier formats can contain message bodies outside the queue. Leave them
      // untouched until the user deliberately clears the extension's local data.
      // Maintenance opens existing partitions only. A reset can delete a
      // partition between databases() and open(). Never recreate it here.
      if (!schema || event.oldVersion !== 0) {
        if (!request.transaction) throw new Error('Missing IndexedDB upgrade transaction');
        request.transaction.abort();
        settled = true;
        if (schema) reject(incompatibleStorage());
        else resolve(null);
        return;
      }
      const database = request.result;
      database.createObjectStore(ENCRYPTION_KEY_CHECK_STORE);
      database.createObjectStore(SWEPT_PENDING_STORE);
      for (const [name, spec] of Object.entries(schema)) {
        const store = database.createObjectStore(name, spec.primaryField === null ? {} : { keyPath: spec.primaryField });
        for (const index of Object.keys(spec.indexes)) {
          store.createIndex(index, index, { unique: index === COVERAGE_SOURCE_SEQUENCE_INDEX });
        }
      }
    };
    request.onblocked = () => {
      if (!settled) {
        settled = true;
        reject(new Error(`IndexedDB upgrade for ${databaseName} is blocked`));
      }
    };
    request.onerror = () => {
      if (!settled) {
        settled = true;
        reject(request.error ?? new Error(`Unable to open IndexedDB database ${databaseName}`));
      }
    };
    request.onsuccess = () => {
      const database = request.result;
      database.onversionchange = () => database.close();
      if (settled) {
        database.close();
        return;
      }
      settled = true;
      resolve(database);
    };
  });
}

function transactionCompletion(transaction: IDBTransaction) {
  return new Promise<void>((resolve, reject) => {
    transaction.oncomplete = () => resolve();
    transaction.onabort = () => reject(
      transaction.error ?? new Error('IndexedDB transaction was aborted'),
    );
    transaction.onerror = () => {
      // The abort event supplies the final transaction error.
    };
  });
}

const EXPIRY_BATCH = 500;
type ExpiryResult = { removed: number; nextExpiry: number | null };

// The desktop key can be unavailable while the browser is running. Use only
// the expiry index and sequence keys. Replay checks the authenticated deadline
// independently, even if an alarm has not run yet.
async function expirePartition(database: IDBDatabase, now: number, limit: number): Promise<ExpiryResult> {
  const transaction = database.transaction([INGESTION_STORES.pendingBodies, SWEPT_PENDING_STORE],
    limit ? 'readwrite' : 'readonly');
  const bodies = transaction.objectStore(INGESTION_STORES.pendingBodies);
  const cursor = bodies.index('expires_at').openKeyCursor();
  const result: ExpiryResult = { removed: 0, nextExpiry: null };
  cursor.onsuccess = () => {
    const row = cursor.result;
    if (!row) return;
    if (typeof row.key !== 'number' || !Number.isSafeInteger(row.key) || row.key < 0) {
      transaction.abort();
      return;
    }
    if (row.key > now || result.removed >= limit) {
      result.nextExpiry = row.key;
      return;
    }
    // A clock correction cannot bring back a removed body. Keep just the
    // sequence and deadline already present in its clear routing fields.
    transaction.objectStore(SWEPT_PENDING_STORE).put(row.key, row.primaryKey);
    bodies.delete(row.primaryKey);
    result.removed++;
    row.continue();
  };
  await transactionCompletion(transaction);
  return result;
}

export async function expirePendingBodies(
  indexedDb: DatabaseFactory = globalThis.indexedDB, now = Date.now(), prefix = INGESTION_DATABASE_NAME_PREFIX,
): Promise<ExpiryResult> {
  if (!Number.isSafeInteger(now) || now < 0) throw new Error('Invalid pending delivery clock');
  let removed = 0;
  let next = Infinity;
  const failures = [];
  for (const { name, version } of await indexedDb.databases()) {
    if (version !== INGESTION_DATABASE_VERSION || !name?.startsWith(`${prefix}-`)
      || !/^[0-9a-f]{64}$/.test(name.slice(prefix.length + 1))) continue;
    let database;
    try {
      database = await openDatabase(indexedDb, name);
      if (!database) continue;
      const result = await expirePartition(database, now, EXPIRY_BATCH - removed);
      removed += result.removed;
      if (result.nextExpiry !== null) next = Math.min(next, result.nextExpiry);
    } catch (error) {
      // A broken partition must not block cleanup of the other accounts.
      failures.push(error);
    } finally {
      database?.close();
    }
  }
  if (failures.length) throw new AggregateError(failures, 'Pending delivery cleanup incomplete');
  return { removed, nextExpiry: Number.isFinite(next) ? next : null };
}

function cursorPage<T>(
  request: IDBRequest<IDBCursorWithValue | null>, limit: number,
  project: (cursor: IDBCursorWithValue) => T, errorMessage: string,
) {
  return new Promise<T[]>((resolve, reject) => {
    const rows: T[] = [];
    request.onerror = () => reject(request.error ?? new Error(errorMessage));
    request.onsuccess = () => {
      const cursor = request.result;
      if (cursor === null || rows.length >= limit) {
        resolve(rows);
        return;
      }
      rows.push(project(cursor));
      cursor.continue();
    };
  });
}

// Raw values stay unknown until the encryption adapter authenticates and decodes each record.
function transactionHandle(
  transaction: IDBTransaction, storeNames: string[], isActive: () => boolean, keyRangeFactory: KeyRangeFactory,
) {
  const allowedStores = new Set(storeNames);
  const objectStore = (storeName: string) => {
    if (!isActive()) throw new Error('IndexedDB transaction handle is no longer active');
    if (!allowedStores.has(storeName)) {
      throw new Error(`Object store ${storeName} is outside this transaction`);
    }
    return transaction.objectStore(storeName);
  };

  return Object.freeze({
    get(storeName: string, key: IDBValidKey) {
      return requestResult<unknown>(objectStore(storeName).get(key));
    },
    getAll(storeName: string) {
      return requestResult<unknown[]>(objectStore(storeName).getAll());
    },
    getAllKeys(storeName: string) {
      return requestResult(objectStore(storeName).getAllKeys());
    },
    getAllKeysFromIndex(storeName: string, indexName: string, key: IDBValidKey, limit?: number) {
      if (limit !== undefined && (!Number.isSafeInteger(limit) || limit < 1 || limit > 10_000)) {
        throw new Error('IndexedDB index page limit must be between 1 and 10000');
      }
      return requestResult(objectStore(storeName).index(indexName).getAllKeys(key, limit));
    },
    getPage(
      storeName: string,
      { afterKey = null, limit = 100 }: { afterKey?: IDBValidKey | null; limit?: number } = {},
    ) {
      if (!Number.isSafeInteger(limit) || limit < 1 || limit > 10_000) {
        throw new Error('IndexedDB page limit must be between 1 and 10000');
      }
      const store = objectStore(storeName);
      const range = afterKey === null
        ? undefined
        : keyRangeFactory.lowerBound(afterKey, true);
      return cursorPage(store.openCursor(range), limit, cursor => ({
        key: structuredClone(cursor.primaryKey),
        value: structuredClone<unknown>(cursor.value),
      }), 'IndexedDB cursor failed');
    },
    getPageFromIndex(
      storeName: string, indexName: string,
      { afterIndexKey = null, limit = 100 }: { afterIndexKey?: IDBValidKey | null; limit?: number } = {},
    ) {
      if (!Number.isSafeInteger(limit) || limit < 1 || limit > 10_000) {
        throw new Error('IndexedDB index page limit must be between 1 and 10000');
      }
      const index = objectStore(storeName).index(indexName);
      const range = afterIndexKey === null
        ? undefined
        : keyRangeFactory.lowerBound(afterIndexKey, true);
      return cursorPage(index.openCursor(range), limit, cursor => ({
        key: structuredClone(cursor.primaryKey),
        indexKey: structuredClone(cursor.key),
        value: structuredClone<unknown>(cursor.value),
      }), 'IndexedDB index cursor failed');
    },
    put(storeName: string, value: unknown, key?: IDBValidKey) {
      const store = objectStore(storeName);
      return requestResult(key === undefined ? store.put(value) : store.put(value, key));
    },
    delete(storeName: string, key: IDBValidKey) {
      return requestResult(objectStore(storeName).delete(key));
    },
    clear(storeName: string) {
      return requestResult(objectStore(storeName).clear());
    },
  });
}

/**
 * Creates the MV3 ingestion adapter. Each call opens the database on demand, commits or aborts one
 * native IndexedDB transaction, and closes the connection, so correctness never depends on a
 * service worker retaining a live connection between wakes.
 */
function createRawStorage(
  indexedDb: DatabaseFactory, prefix: string, legacyPrefix: string, schema: Schema,
  {
    creatorAccountId,
    installationId,
    databaseName = null,
    cryptoApi = globalThis.crypto,
    keyRangeFactory = indexedDb?.keyRangeFactory ?? globalThis.IDBKeyRange,
  }: StorageOptions,
) {
  if (typeof indexedDb?.open !== 'function') throw new Error('IndexedDB is unavailable');
  if (databaseName === null && (typeof creatorAccountId !== 'string' || creatorAccountId.length === 0)) {
    throw new Error('creatorAccountId is required unless an explicit test databaseName is supplied');
  }
  const resolvedName = databaseName === null
    ? partitionName(prefix, creatorAccountId, installationId, cryptoApi)
    : Promise.resolve(databaseName);
  let checkedProfile = false;

  return Object.freeze({
    databaseName: resolvedName,
    async runTransaction<T>(
      mode: StorageMode, storeNames: string[],
      work: (handle: ReturnType<typeof transactionHandle>) => Promise<T>,
      { signal, assertCurrent }: TransactionGuard = {},
    ) {
      signal?.throwIfAborted();
      assertCurrent?.();
      if (mode !== 'readonly' && mode !== 'readwrite') {
        throw new Error(`Unsupported IndexedDB transaction mode ${String(mode)}`);
      }
      if (!Array.isArray(storeNames) || storeNames.length === 0) {
        throw new Error('An IndexedDB transaction requires at least one object store');
      }
      if (typeof work !== 'function') throw new Error('IndexedDB transaction work is required');

      const openedName = await resolvedName;
      if (!checkedProfile) {
        // Earlier development databases can belong to a different account
        // or installation. Check names and versions without opening them.
        const databases = await indexedDb.databases();
        if (databases.some(({ name, version }) => name?.startsWith(`${legacyPrefix}-`)
          || (name?.startsWith(`${prefix}-`) && version !== INGESTION_DATABASE_VERSION))) {
          throw incompatibleStorage();
        }
        checkedProfile = true;
      }
      const database = await openDatabase(indexedDb, openedName, schema);
      let active = true;
      let transaction: NativeTransaction | undefined;
      let requests: { handle: ReturnType<typeof transactionHandle>; stop(): void } | undefined;
      const abort = () => {
        try { transaction?.abort(); } catch { /* Already completed. */ }
      };
      try {
        signal?.throwIfAborted();
        assertCurrent?.();
        const transactionStores = [...new Set([...storeNames, ENCRYPTION_KEY_CHECK_STORE])];
        if (storeNames.includes(INGESTION_STORES.pendingBodies)) transactionStores.push(SWEPT_PENDING_STORE);
        transaction = database.transaction(transactionStores, mode);
        const releaseAsyncWorkHold = transaction.__ofca_hold_for_async_work?.() ?? (() => {});
        const completion = transactionCompletion(transaction);
        void completion.catch(() => undefined);
        signal?.addEventListener('abort', abort, { once: true });
        const handle = transactionHandle(
          transaction,
          transactionStores,
          () => active,
          keyRangeFactory,
        );
        requests = scheduleIndexedDbRequests(transaction, transactionStores[0], handle);
        let result;
        try {
          result = await work(requests.handle);
          signal?.throwIfAborted();
          assertCurrent?.();
        } catch (error) {
          active = false;
          requests.stop();
          releaseAsyncWorkHold();
          try {
            transaction.abort();
          } catch {
            // A request failure may already have aborted the transaction.
          }
          await completion.catch(() => undefined);
          throw error;
        }
        active = false;
        requests.stop();
        releaseAsyncWorkHold();
        await completion;
        return result;
      } finally {
        active = false;
        requests?.stop();
        signal?.removeEventListener('abort', abort);
        database.close();
      }
    },
  });
}

export function createAccountStorage<Rows extends IngestionRows>(
  indexedDb: DatabaseFactory, options: StorageOptions, prefix: string, legacyPrefix: string, schema: StoreLayout<Rows>,
): AccountStorage<Rows> {
  const {
    encryptionKey,
    cryptoApi = globalThis.crypto,
    transactionKeepAlive = globalThis.IDBKeyRange !== undefined,
  } = options;
  if (encryptionKey === undefined || encryptionKey === null) {
    throw new Error('Full-mode encryption key is required');
  }
  const raw = createRawStorage(indexedDb, prefix, legacyPrefix, schema, options);
  return createEncryptedIndexedDbStorage(raw, {
    encryptionKey,
    databaseName: raw.databaseName,
    storeSpecs: schema,
    cryptoApi,
    ...(options.onPendingExpiry && { onPendingExpiry: options.onPendingExpiry }),
    transactionKeepAlive,
  });
}

export function createReadOnlyIndexedDbIngestionStorage(
  indexedDb: DatabaseFactory = globalThis.indexedDB,
  options: StorageOptions = {},
) {
  return createAccountStorage<IngestionRows>(indexedDb, options, INGESTION_DATABASE_NAME_PREFIX,
    LEGACY_INGESTION_DATABASE_NAME_PREFIX, STORE_SPECS);
}
