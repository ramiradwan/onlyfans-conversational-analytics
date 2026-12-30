import { DELETE_INTENT_KEY } from './deletion-state.mts';

export function deleteDatabase(indexedDb: IDBFactory, databaseName: string) {
  return new Promise<void>((resolve, reject) => {
    const request = indexedDb.deleteDatabase(databaseName);
    request.onsuccess = () => resolve();
    request.onerror = () => reject(request.error ?? new Error('IndexedDB deletion failed'));
    request.onblocked = () => reject(new Error('IndexedDB deletion was blocked'));
  });
}

export async function extensionDatabaseNames(indexedDb = globalThis.indexedDB) {
  if (typeof indexedDb?.databases !== 'function') {
    throw new Error('IndexedDB database enumeration is unavailable');
  }
  const databases = await indexedDb.databases();
  return databases
    .map((entry) => entry?.name)
    .filter((name): name is string => typeof name === 'string' && name.length > 0);
}

async function clearLocalStoragePreservingIntent(storage: chrome.storage.StorageArea) {
  const stored = await storage.get(null);
  const keys = Object.keys(stored ?? {}).filter((key) => key !== DELETE_INTENT_KEY);
  if (keys.length > 0) await storage.remove(keys);
}

export async function clearExtensionLocalData({
  chromeApi = globalThis.chrome,
  indexedDb = globalThis.indexedDB,
} = {}) {
  if (
    !chromeApi?.storage?.local?.get
    || !chromeApi?.storage?.local?.remove
    || !chromeApi?.storage?.session?.clear
  ) {
    throw new Error('Chrome storage clearing is unavailable');
  }

  const failures: { stage: string; database_name?: string }[] = [];
  let databaseNames: string[] = [];
  try {
    databaseNames = await extensionDatabaseNames(indexedDb);
  } catch {
    failures.push({ stage: 'database_enumeration' });
  }

  for (const databaseName of databaseNames) {
    try {
      await deleteDatabase(indexedDb, databaseName);
    } catch {
      failures.push({ stage: 'database_delete', database_name: databaseName });
    }
  }

  try {
    await clearLocalStoragePreservingIntent(chromeApi.storage.local);
  } catch {
    failures.push({ stage: 'local_storage_clear' });
  }

  try {
    await chromeApi.storage.session.clear();
  } catch {
    failures.push({ stage: 'session_storage_clear' });
  }

  if (!failures.length) {
    try {
      const [databases, local, session] = await Promise.all([
        extensionDatabaseNames(indexedDb), chromeApi.storage.local.get(null), chromeApi.storage.session.get(null),
      ]);
      if (databases.length || Object.keys(local).some(key => key !== DELETE_INTENT_KEY) || Object.keys(session).length) {
        failures.push({ stage: 'data_remaining' });
      }
    } catch { failures.push({ stage: 'verification' }); }
  }

  if (failures.length > 0) {
    throw Object.assign(new Error('Extension local-data deletion is incomplete'), {
      code: 'delete_incomplete', failures,
    });
  }

  return Object.freeze({ deleted_databases: databaseNames.length });
}
