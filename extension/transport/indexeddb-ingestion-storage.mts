import type { AuthoringRows } from './durable-outbox.mts';
import { INGESTION_STORES } from './durable-outbox.mts';
import {
  STORE_SPECS, createAccountStorage, expirePendingBodies as expireBodies, partitionName,
} from './read-only-indexeddb-ingestion-storage.mts';
import type { DatabaseFactory, StorageOptions } from './read-only-indexeddb-ingestion-storage.mts';

export { INGESTION_DATABASE_VERSION } from './read-only-indexeddb-ingestion-storage.mts';
export const LEGACY_INGESTION_DATABASE_NAME_PREFIX = 'onlyfans-agent-account-v2';
export const INGESTION_DATABASE_NAME_PREFIX = 'onlyfans-agent-encrypted-account-v1';

export function expirePendingBodies(indexedDb: DatabaseFactory = globalThis.indexedDB, now = Date.now()) {
  return expireBodies(indexedDb, now, INGESTION_DATABASE_NAME_PREFIX);
}

const AUTHORING_STORE_SPECS = Object.freeze({
  ...STORE_SPECS,
  [INGESTION_STORES.commandResults]: Object.freeze({
    primaryField: 'key',
    primaryProtection: 'hmac',
    indexes: Object.freeze({}),
  }),
});

export function accountDatabaseName(creatorAccountId: string, installationId: string, cryptoApi = globalThis.crypto) {
  return partitionName(INGESTION_DATABASE_NAME_PREFIX, creatorAccountId, installationId, cryptoApi);
}

export function createIndexedDbIngestionStorage(
  indexedDb: DatabaseFactory = globalThis.indexedDB,
  options: StorageOptions = {},
) {
  return createAccountStorage<AuthoringRows>(indexedDb, options, INGESTION_DATABASE_NAME_PREFIX,
    LEGACY_INGESTION_DATABASE_NAME_PREFIX, AUTHORING_STORE_SPECS);
}
