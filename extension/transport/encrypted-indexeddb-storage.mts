import { isRecord } from '../contracts/values.mts';
import { isMessageObservation } from '../protocol/message-observation.mts';
import type { IndexKey, IndexNames, IngestionRows, IngestionTransaction, PrimaryKey, StoreName, TransactionGuard } from './ingestion-types.mts';
import type {
  AccountStorage, Protection, RawStorage, RawTransaction, Schema, StoreSpec,
} from './read-only-indexeddb-ingestion-storage.mts';

type EncryptionKey = string | Uint8Array | ArrayBuffer;
type Keys = { encryption: CryptoKey; index: CryptoKey; comparison: CryptoKey };
type LogicalKey = string | number;

interface RecordOptions {
  storeName: string;
  spec: StoreSpec;
  keys: Keys;
  cryptoApi: Crypto;
}

interface EncryptionOptions {
  encryptionKey: EncryptionKey;
  databaseName: string | Promise<string>;
  storeSpecs: Schema;
  cryptoApi?: Crypto;
  transactionKeepAlive?: boolean;
  onPendingExpiry?: (expiresAt: number) => void;
}

const FORMAT = 'ofca-idb-aesgcm/v1';
export const ENCRYPTION_KEY_CHECK_STORE = '__ofca_encryption_key_check';
export const SWEPT_PENDING_STORE = '__ofca_expired_pending';
const ENCRYPTION_INFO = new TextEncoder().encode('ofca-extension-indexeddb-encryption-v1');
const INDEX_INFO = new TextEncoder().encode('ofca-extension-indexeddb-index-v1');
const COMPARISON_INFO = new TextEncoder().encode('ofca-extension-indexeddb-message-comparison-v1');
const HKDF_SALT = new TextEncoder().encode('ofca-extension-indexeddb-hkdf-v1');
const KEEPALIVE_KEY = '__ofca_encrypted_transaction_keepalive__';
const HISTORY_JOB_INVENTORY_SUFFIX = ':inventory';
const HISTORY_JOB_CONVERSATION_MARKER = ':conversation:';

function compareKeys(left: LogicalKey, right: LogicalKey) {
  if (left < right) return -1;
  if (left > right) return 1;
  return 0;
}

function canonical(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(canonical);
  if (isRecord(value)) {
    return Object.fromEntries(
      Object.keys(value).sort().map((key) => [key, canonical(value[key])]),
    );
  }
  return value;
}

function canonicalJson(value: unknown) {
  return JSON.stringify(canonical(value));
}

function bytesToBase64(bytes: Uint8Array) {
  let encoded = '';
  for (let offset = 0; offset < bytes.length; offset += 0x8000) {
    encoded += String.fromCharCode(...bytes.subarray(offset, offset + 0x8000));
  }
  return btoa(encoded);
}

function base64ToBytes(value: unknown) {
  if (typeof value !== 'string' || value.length === 0 || !/^[A-Za-z0-9+/]+={0,2}$/.test(value)) {
    throw new Error('Full-mode encryption key is invalid');
  }
  let decoded;
  try {
    decoded = atob(value);
  } catch {
    throw new Error('Full-mode encryption key is invalid');
  }
  return Uint8Array.from(decoded, (character) => character.charCodeAt(0));
}

function keyBytes(value: EncryptionKey) {
  if (typeof value === 'string') return base64ToBytes(value);
  if (value instanceof Uint8Array) return new Uint8Array(value);
  if (value instanceof ArrayBuffer) return new Uint8Array(value.slice(0));
  throw new Error('Full-mode encryption key is required');
}

function validatedSpec(storeSpecs: Schema, storeName: string) {
  const spec = storeSpecs[storeName];
  if (!spec) throw new Error(`Encrypted IndexedDB store ${storeName} is not declared`);
  return spec;
}

function field(value: unknown, name: string) {
  return isRecord(value) ? value[name] : undefined;
}

function logicalPrimary(spec: StoreSpec, value: unknown, suppliedKey: unknown) {
  const key = spec.primaryField === null ? suppliedKey : field(value, spec.primaryField);
  if (key === undefined || key === null) throw new Error('Encrypted IndexedDB record key is required');
  return key;
}

function routeFields(spec: StoreSpec) {
  return [
    ...(spec.primaryField === null ? [] : [spec.primaryField]),
    ...Object.keys(spec.indexes),
  ];
}

function routeDocument(storeName: string, rawPrimary: IDBValidKey, rawIndexes: Record<string, unknown>) {
  return {
    format: FORMAT,
    store: storeName,
    primary_key: rawPrimary,
    indexes: rawIndexes,
  };
}

async function deriveKeys(encryptionKey: EncryptionKey, databaseName: string, cryptoApi: Crypto) {
  if (!cryptoApi?.subtle || typeof cryptoApi.getRandomValues !== 'function') {
    throw new Error('Web Crypto is required for Full-mode encrypted storage');
  }
  const source = keyBytes(encryptionKey);
  if (source.byteLength !== 32) {
    source.fill(0);
    throw new Error('Full-mode encryption key must contain 32 bytes');
  }
  try {
    const root = await cryptoApi.subtle.importKey('raw', source, 'HKDF', false, ['deriveKey']);
    const databaseBinding = new TextEncoder().encode(databaseName);
    const parameters = (label: Uint8Array) => ({
      name: 'HKDF', hash: 'SHA-256', salt: HKDF_SALT,
      info: new Uint8Array([...label, 0, ...databaseBinding]),
    });
    const hmac = { name: 'HMAC', hash: 'SHA-256', length: 256 };
    const [encryption, index, comparison] = await Promise.all([
      cryptoApi.subtle.deriveKey(parameters(ENCRYPTION_INFO), root,
        { name: 'AES-GCM', length: 256 }, false, ['encrypt', 'decrypt']),
      cryptoApi.subtle.deriveKey(parameters(INDEX_INFO), root, hmac, false, ['sign']),
      cryptoApi.subtle.deriveKey(parameters(COMPARISON_INFO), root, hmac, false, ['sign']),
    ]);
    return { encryption, index, comparison };
  } finally {
    source.fill(0);
  }
}

async function hmacHex(value: unknown, keys: Keys, cryptoApi: Crypto) {
  if (typeof value !== 'string' && typeof value !== 'number') {
    throw new Error('Encrypted IndexedDB routing key is invalid');
  }
  const material = new TextEncoder().encode(canonicalJson([typeof value, value]));
  const signature = new Uint8Array(await cryptoApi.subtle.sign('HMAC', keys.index, material));
  return [...signature].map((byte) => byte.toString(16).padStart(2, '0')).join('');
}

function historyJobRoute(key: unknown) {
  if (typeof key !== 'string' || key.length === 0) {
    throw new Error('Encrypted history job routing key is invalid');
  }
  if (key === 'catchup:active' || key === 'catchup:control') {
    return { generationId: 'catchup', kindOrder: '2', rangeStart: false };
  }
  if (key === 'signing:bootstrap') return { generationId: 'signing', kindOrder: '2', rangeStart: false };
  const conversationIndex = key.indexOf(HISTORY_JOB_CONVERSATION_MARKER);
  if (conversationIndex > 0) {
    const generationId = key.slice(0, conversationIndex);
    const conversationId = key.slice(
      conversationIndex + HISTORY_JOB_CONVERSATION_MARKER.length,
    );
    if (generationId.includes(':')) {
      throw new Error('Encrypted history job generation is invalid');
    }
    return {
      generationId,
      kindOrder: '1',
      rangeStart: conversationId.length === 0,
    };
  }
  if (key.endsWith(HISTORY_JOB_INVENTORY_SUFFIX)) {
    const generationId = key.slice(0, -HISTORY_JOB_INVENTORY_SUFFIX.length);
    if (!generationId || generationId.includes(':')) {
      throw new Error('Encrypted history job generation is invalid');
    }
    return {
      generationId,
      kindOrder: '0',
      rangeStart: false,
    };
  }
  throw new Error('Encrypted history job routing key is invalid');
}

async function historyJobToken(key: unknown, keys: Keys, cryptoApi: Crypto) {
  const route = historyJobRoute(key);
  const generationToken = await hmacHex(route.generationId, keys, cryptoApi);
  const memberToken = route.rangeStart ? '' : await hmacHex(key, keys, cryptoApi);
  return `hj1:${generationToken}:${route.kindOrder}:${memberToken}`;
}

async function tokenFor(key: unknown, protection: Protection, keys: Keys, cryptoApi: Crypto) {
  if (protection === 'clear') {
    if (typeof key !== 'number' || !Number.isSafeInteger(key) || key < 0) {
      throw new Error('Clear IndexedDB routing keys must be non-negative safe integers');
    }
    return key;
  }
  if (protection === 'history-job') {
    return historyJobToken(key, keys, cryptoApi);
  }
  if (protection !== 'hmac') {
    throw new Error('Encrypted IndexedDB routing key is invalid');
  }
  return `h1:${await hmacHex(key, keys, cryptoApi)}`;
}

async function encryptedRecord({
  storeName,
  value,
  suppliedKey,
  spec,
  keys,
  cryptoApi,
}: RecordOptions & { value: unknown; suppliedKey?: LogicalKey | undefined }) {
  const cloned = structuredClone(value);
  if (storeName === 'messages' && !isMessageRow(cloned)) throw new Error('Invalid stored message receipt');
  if (storeName === 'outbox') {
    const change = field(cloned, 'change');
    // A legacy in-line body would survive the key-independent expiry sweep.
    if (isRecord(change) && (change.type === 'message.upsert' || (change.type === 'message.pending'
      && Object.keys(change).some(key => !['type', 'message_id', 'chat_id'].includes(key))))) {
      throw new Error('Pending message content belongs in the expiring body store');
    }
  }
  const primary = logicalPrimary(spec, cloned, suppliedKey);
  const rawPrimary = await tokenFor(primary, spec.primaryProtection, keys, cryptoApi);
  const rawIndexes: Record<string, LogicalKey> = {};
  for (const [name, protection] of Object.entries(spec.indexes)) {
    rawIndexes[name] = await tokenFor(field(cloned, name), protection, keys, cryptoApi);
  }
  const route = routeDocument(storeName, rawPrimary, rawIndexes);
  const plaintext = new TextEncoder().encode(canonicalJson({ key: primary, value: cloned }));
  const nonce = cryptoApi.getRandomValues(new Uint8Array(12));
  const ciphertext = new Uint8Array(await cryptoApi.subtle.encrypt(
    {
      name: 'AES-GCM',
      iv: nonce,
      additionalData: new TextEncoder().encode(canonicalJson(route)),
      tagLength: 128,
    },
    keys.encryption,
    plaintext,
  ));
  const envelope: Record<string, LogicalKey> = {
    __ofca_format: FORMAT,
    __ofca_nonce: bytesToBase64(nonce),
    __ofca_ciphertext: bytesToBase64(ciphertext),
  };
  if (spec.primaryField !== null) envelope[spec.primaryField] = rawPrimary;
  for (const [field, rawIndex] of Object.entries(rawIndexes)) envelope[field] = rawIndex;
  return { envelope, primary, rawPrimary };
}

async function decryptedRecord({
  storeName,
  envelope,
  rawPrimary,
  spec,
  keys,
  cryptoApi,
}: RecordOptions & { rawPrimary: IDBValidKey; envelope: unknown }) {
  try {
    if (!isRecord(envelope)) {
      throw new Error('envelope');
    }
    const expectedFields = [
      '__ofca_format',
      '__ofca_nonce',
      '__ofca_ciphertext',
      ...routeFields(spec),
    ].sort();
    if (
      envelope.__ofca_format !== FORMAT
      || canonicalJson(Object.keys(envelope).sort()) !== canonicalJson(expectedFields)
    ) throw new Error('format');
    const routedPrimary = spec.primaryField === null ? rawPrimary : envelope[spec.primaryField];
    if (canonicalJson(routedPrimary) !== canonicalJson(rawPrimary)) throw new Error('primary');
    const rawIndexes = Object.fromEntries(
      Object.keys(spec.indexes).map((field) => [field, envelope[field]]),
    );
    const route = routeDocument(storeName, rawPrimary, rawIndexes);
    const nonce = base64ToBytes(envelope.__ofca_nonce);
    if (nonce.byteLength !== 12) throw new Error('nonce');
    const plaintext = await cryptoApi.subtle.decrypt(
      {
        name: 'AES-GCM',
        iv: nonce,
        additionalData: new TextEncoder().encode(canonicalJson(route)),
        tagLength: 128,
      },
      keys.encryption,
      base64ToBytes(envelope.__ofca_ciphertext),
    );
    const decoded: unknown = JSON.parse(new TextDecoder().decode(plaintext));
    if (
      !isRecord(decoded)
      || canonicalJson(Object.keys(decoded).sort()) !== canonicalJson(['key', 'value'])
    ) throw new Error('plaintext');
    const recalculated = await encryptedRouteOnly(
      storeName,
      decoded.value,
      decoded.key,
      spec,
      keys,
      cryptoApi,
    );
    if (canonicalJson(recalculated) !== canonicalJson(route)) throw new Error('route');
    return { key: decoded.key, value: structuredClone(decoded.value) };
  } catch {
    throw new Error('Full-mode encrypted storage could not be authenticated');
  }
}

async function encryptedRouteOnly(
  storeName: string, value: unknown, primary: unknown, spec: StoreSpec, keys: Keys, cryptoApi: Crypto,
) {
  const expectedPrimary = logicalPrimary(spec, value, spec.primaryField === null ? primary : undefined);
  if (canonicalJson(expectedPrimary) !== canonicalJson(primary)) throw new Error('primary');
  const rawPrimary = await tokenFor(primary, spec.primaryProtection, keys, cryptoApi);
  const rawIndexes: Record<string, LogicalKey> = {};
  for (const [name, protection] of Object.entries(spec.indexes)) {
    rawIndexes[name] = await tokenFor(field(value, name), protection, keys, cryptoApi);
  }
  return routeDocument(storeName, rawPrimary, rawIndexes);
}

function primaryKey<S extends string>(storeName: S, key: unknown): key is PrimaryKey<S> {
  return storeName === 'outbox' || storeName === 'pending_bodies' ? typeof key === 'number' : typeof key === 'string';
}

function indexKey<S extends keyof IndexNames>(protection: Protection, key: unknown): key is IndexKey<S> {
  return protection === 'clear' ? typeof key === 'number' : typeof key === 'string';
}

const MESSAGE_FIELDS = ['message_id', 'chat_id', 'last_source_seq', 'last_origin'];
const RECEIPT_FIELDS = new Set([...MESSAGE_FIELDS, 'immutable_mac', 'wording_mac', 'event_kind_mac',
  'observation', 'evidence_since_seq', 'missing', 'oversized_bytes']);
const TOMBSTONE_FIELDS = new Set([...MESSAGE_FIELDS, 'tombstone']);

function isComparison(value: unknown) {
  return typeof value === 'string' && /^[A-Za-z0-9+/]{43}=$/.test(value);
}

// Keep the runtime boundary closed even for untyped callers and extra properties on typed objects.
function isMessageRow(value: unknown) {
  if (!isRecord(value) || typeof value.message_id !== 'string' || !value.message_id
    || typeof value.chat_id !== 'string' || !value.chat_id
    || !Number.isSafeInteger(value.last_source_seq)
    || (value.last_origin !== 'passive' && value.last_origin !== 'signer')) return false;
  if (value.tombstone === true) return Object.keys(value).every(key => TOMBSTONE_FIELDS.has(key));
  return Object.keys(value).every(key => RECEIPT_FIELDS.has(key))
    && (value.missing === undefined || value.missing === true)
    && (value.oversized_bytes === undefined || (typeof value.oversized_bytes === 'number'
      && Number.isSafeInteger(value.oversized_bytes) && value.oversized_bytes > 0 && value.missing === true))
    && (value.evidence_since_seq === undefined || (typeof value.evidence_since_seq === 'number'
      && Number.isSafeInteger(value.evidence_since_seq) && value.evidence_since_seq > 0
      && value.evidence_since_seq <= Number(value.last_source_seq)))
    && isComparison(value.immutable_mac) && isComparison(value.wording_mac)
    && (value.event_kind_mac === null || isComparison(value.event_kind_mac))
    && (value.observation === undefined || isMessageObservation(value.observation, value.message_id));
}

function transactionHandle<Rows extends IngestionRows>(
  raw: RawTransaction, storeSpecs: Schema, keys: Keys, cryptoApi: Crypto,
  canCompare: () => boolean,
  noteExpiry: (expiresAt: number) => void,
): IngestionTransaction<Rows> {
  async function decrypt<S extends StoreName<Rows>>(storeName: S, rawPrimary: IDBValidKey, envelope: unknown) {
    const row = await decryptedRecord({
      storeName, envelope, rawPrimary,
      spec: validatedSpec(storeSpecs, storeName),
      keys, cryptoApi,
    });
    if (!primaryKey(storeName, row.key)) throw new Error('Invalid IndexedDB record key');
    // Only the corresponding typed put writes Rows[S]. The envelope, store,
    // primary key and indexes have all been authenticated before this boundary.
    return { key: row.key, value: row.value as Rows[S] };
  }

  async function readRecords<S extends StoreName<Rows>>(storeName: S, rawKeys: IDBValidKey[]) {
    const envelopes = await Promise.all(rawKeys.map(key => raw.get(storeName, key)));
    return Promise.all(rawKeys.map((key, index) => decrypt(storeName, key, envelopes[index])));
  }

  const handle: IngestionTransaction<Rows> = {
    async wasSwept(sourceSeq, expiresAt) {
      return (await raw.get(SWEPT_PENDING_STORE, sourceSeq)) === expiresAt;
    },
    async messageComparison(messageId, field, value) {
      if (!canCompare()) throw new Error('Message comparison requires an active message transaction');
      // JSON framing also preserves lone UTF-16 surrogates in exact wording comparisons.
      const input = new TextEncoder().encode(JSON.stringify([messageId, field, value]));
      return bytesToBase64(new Uint8Array(await cryptoApi.subtle.sign('HMAC', keys.comparison, input)));
    },
    async get(storeName, key) {
      const spec = validatedSpec(storeSpecs, storeName);
      const rawKey = await tokenFor(key, spec.primaryProtection, keys, cryptoApi);
      const envelope = await raw.get(storeName, rawKey);
      return envelope === undefined ? undefined : (await decrypt(storeName, rawKey, envelope)).value;
    },
    async getAll(storeName) {
      const rawKeys = await raw.getAllKeys(storeName);
      const records = await readRecords(storeName, rawKeys);
      return records.sort((left, right) => compareKeys(left.key, right.key)).map((row) => row.value);
    },
    async getAllKeys(storeName) {
      const rawKeys = await raw.getAllKeys(storeName);
      const records = await readRecords(storeName, rawKeys);
      return records.map((row) => row.key).sort(compareKeys);
    },
    async getAllKeysFromIndex(storeName, indexName, key, limit) {
      const spec = validatedSpec(storeSpecs, storeName);
      const protection = spec.indexes[indexName];
      if (protection === undefined) throw new Error(`Encrypted IndexedDB index ${indexName} is not declared`);
      const rawIndexKey = await tokenFor(key, protection, keys, cryptoApi);
      const rawKeys = await raw.getAllKeysFromIndex(storeName, indexName, rawIndexKey, limit);
      const records = await readRecords(storeName, rawKeys);
      return records.map((row) => row.key).sort(compareKeys);
    },
    async getPage(storeName, options = {}) {
      const spec = validatedSpec(storeSpecs, storeName);
      const afterKey = options.afterKey ?? null;
      const rawAfterKey = afterKey === null
        ? null
        : await tokenFor(afterKey, spec.primaryProtection, keys, cryptoApi);
      const rows = await raw.getPage(storeName, { ...options, afterKey: rawAfterKey });
      const decrypted = await Promise.all(
        rows.map((row) => decrypt(storeName, row.key, row.value)),
      );
      return decrypted.map((row) => ({ key: row.key, value: row.value }));
    },
    async getPageFromIndex(storeName, indexName, options = {}) {
      const spec = validatedSpec(storeSpecs, storeName);
      const protection = spec.indexes[indexName];
      if (protection === undefined) throw new Error(`Encrypted IndexedDB index ${indexName} is not declared`);
      const afterIndexKey = options.afterIndexKey ?? null;
      const rawAfterIndexKey = afterIndexKey === null
        ? null
        : await tokenFor(afterIndexKey, protection, keys, cryptoApi);
      const rows = await raw.getPageFromIndex(
        storeName,
        indexName,
        { ...options, afterIndexKey: rawAfterIndexKey },
      );
      const decrypted = await Promise.all(
        rows.map((row) => decrypt(storeName, row.key, row.value)),
      );
      return decrypted.map(row => {
        const key = field(row.value, indexName);
        if (!indexKey<typeof storeName>(protection, key)) throw new Error('Invalid IndexedDB index key');
        return { ...row, indexKey: key };
      });
    },
    async put(storeName, value, key) {
      const spec = validatedSpec(storeSpecs, storeName);
      if (spec.primaryField !== null && key !== undefined) {
        throw new Error('A supplied key is invalid for a key-path IndexedDB store');
      }
      const encrypted = await encryptedRecord({
        storeName,
        value,
        suppliedKey: key,
        spec,
        keys,
        cryptoApi,
      });
      if (!primaryKey(storeName, encrypted.primary)) throw new Error('Invalid IndexedDB record key');
      if (spec.primaryField === null) await raw.put(storeName, encrypted.envelope, encrypted.rawPrimary);
      else await raw.put(storeName, encrypted.envelope);
      if (storeName === 'pending_bodies' && typeof encrypted.envelope.expires_at === 'number') {
        noteExpiry(encrypted.envelope.expires_at);
      }
      return encrypted.primary;
    },
    async delete(storeName, key) {
      const spec = validatedSpec(storeSpecs, storeName);
      const rawKey = await tokenFor(key, spec.primaryProtection, keys, cryptoApi);
      if (storeName === 'pending_bodies') await raw.delete(SWEPT_PENDING_STORE, rawKey);
      return raw.delete(storeName, rawKey);
    },
    async clear(storeName) {
      validatedSpec(storeSpecs, storeName);
      if (storeName === 'pending_bodies') await raw.clear(SWEPT_PENDING_STORE);
      return raw.clear(storeName);
    },
  };
  return Object.freeze(handle);
}

async function keepTransactionAlive(raw: RawTransaction, storeName: string, active: () => boolean) {
  while (active()) {
    await raw.get(storeName, KEEPALIVE_KEY);
  }
}

async function assertPartitionKey(
  raw: RawTransaction, mode: 'readonly' | 'readwrite', databaseName: string, keys: Keys, cryptoApi: Crypto,
) {
  const material = new TextEncoder().encode(`ofca-key-check-v1:${databaseName}`);
  const signature = new Uint8Array(await cryptoApi.subtle.sign('HMAC', keys.index, material));
  const expected = {
    format: 'ofca-idb-key-check/v1',
    check: bytesToBase64(signature),
  };
  const saved = await raw.get(ENCRYPTION_KEY_CHECK_STORE, 'key');
  if (saved === undefined) {
    if (mode !== 'readwrite') {
      throw new Error('Full-mode encrypted storage has not been initialized');
    }
    await raw.put(ENCRYPTION_KEY_CHECK_STORE, expected, 'key');
    return;
  }
  if (canonicalJson(saved) !== canonicalJson(expected)) {
    throw new Error('Full-mode encryption key does not match this account partition');
  }
}

export function createEncryptedIndexedDbStorage<Rows extends IngestionRows>(rawStorage: RawStorage, {
  encryptionKey,
  databaseName,
  storeSpecs,
  onPendingExpiry,
  cryptoApi = globalThis.crypto,
  transactionKeepAlive = globalThis.IDBKeyRange !== undefined,
}: EncryptionOptions): AccountStorage<Rows> {
  if (!rawStorage?.runTransaction) throw new Error('Raw IndexedDB storage is required');
  const resolvedName = Promise.resolve(databaseName);
  const keys = resolvedName.then((name) => deriveKeys(encryptionKey, name, cryptoApi));
  return Object.freeze({
    databaseName: resolvedName,
    async runTransaction<T>(
      mode: 'readonly' | 'readwrite', storeNames: StoreName<Rows>[],
      work: (handle: IngestionTransaction<Rows>) => Promise<T>, options: TransactionGuard = {},
    ) {
      options.signal?.throwIfAborted();
      options.assertCurrent?.();
      const derived = await keys;
      const openedName = await resolvedName;
      let earliest = Infinity;
      const result = await rawStorage.runTransaction(mode, storeNames, async (raw) => {
        let active = true;
        const store = storeNames[0];
        const keepalive = transactionKeepAlive && store !== undefined
          ? keepTransactionAlive(raw, store, () => active)
          : null;
        try {
          await assertPartitionKey(raw, mode, openedName, derived, cryptoApi);
          return await work(transactionHandle<Rows>(raw, storeSpecs, derived, cryptoApi,
            () => active && storeNames.includes('messages'),
            deadline => { earliest = Math.min(earliest, deadline); }));
        } finally {
          active = false;
          await keepalive;
        }
      }, options);
      if (Number.isFinite(earliest)) onPendingExpiry?.(earliest);
      return result;
    },
  });
}
