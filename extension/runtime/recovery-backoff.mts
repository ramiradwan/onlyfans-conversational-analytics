import { SerialExecutor } from './operation-scope.mts';

export const CONNECTION_RECOVERY_KEY = 'companion_recovery_v1';
export const CONNECTION_RECONCILE_ALARM = 'ofca-agent-reconcile';
export const CONNECTION_RECONCILE_PERIOD_MINUTES = 1;
const SCHEMA = 'ofca-connection-recovery/v1';
export const CONNECTION_STABLE_MS = 10_000;
export const CONNECTION_COOLDOWN_MS = 300_000;
export const CONNECTION_ATTEMPT_LIMIT = 6;

export function connectionRetryDelay(attempt: number, random = Math.random, baseMs = 1_000, maxMs = 60_000) {
  if (attempt >= CONNECTION_ATTEMPT_LIMIT) return CONNECTION_COOLDOWN_MS;
  const exponential = Math.min(maxMs, baseMs * 2 ** Math.max(0, attempt - 1));
  return Math.min(maxMs, Math.max(baseMs, Math.round(exponential * (0.8 + 0.4 * random()))));
}

interface RecoveryState {
  schema: typeof SCHEMA;
  attempts: number;
  next_attempt_at: number;
}

function isRecoveryState(value: unknown): value is RecoveryState {
  return typeof value === 'object' && value !== null && Object.keys(value).length === 3
    && 'schema' in value && value.schema === SCHEMA
    && 'attempts' in value && typeof value.attempts === 'number' && Number.isSafeInteger(value.attempts)
    && value.attempts >= 0 && value.attempts <= CONNECTION_ATTEMPT_LIMIT
    && 'next_attempt_at' in value && typeof value.next_attempt_at === 'number'
    && Number.isSafeInteger(value.next_attempt_at) && value.next_attempt_at >= 0;
}

/** Reserve before opening a channel. UI polls, alarms and worker restarts share the same budget. */
export function createConnectionRecovery({ storage, now = Date.now, random = Math.random }: {
  storage: Pick<chrome.storage.StorageArea, 'get' | 'set'>;
  now?: () => number;
  random?: () => number;
}) {
  const queue = new SerialExecutor();
  return Object.freeze({
    retryAfterMs() {
      return queue.run(async () => {
        const saved = (await storage.get([CONNECTION_RECOVERY_KEY]))[CONNECTION_RECOVERY_KEY];
        const next = saved && typeof saved === 'object' && 'next_attempt_at' in saved ? saved.next_attempt_at : null;
        return Math.max(0, Number(next ?? 0) - now());
      });
    },
    reserve() {
      return queue.run(async () => {
        const saved = (await storage.get([CONNECTION_RECOVERY_KEY]))[CONNECTION_RECOVERY_KEY];
        if (saved !== undefined && !isRecoveryState(saved)) {
          throw new Error('Invalid connection recovery state');
        }
        const time = now();
        if (saved && time < saved.next_attempt_at) {
          throw Object.assign(new Error('Automatic connection recovery is cooling down'), {
            code: 'companion_recovery_backoff', retryAfterMs: saved.next_attempt_at - time,
          });
        }
        // A completed circuit cooldown admits one new bounded sequence.
        const attempts = (saved?.attempts === CONNECTION_ATTEMPT_LIMIT ? 0 : saved?.attempts ?? 0) + 1;
        await storage.set({ [CONNECTION_RECOVERY_KEY]: { schema: SCHEMA, attempts,
          next_attempt_at: time + connectionRetryDelay(attempts, random) } });
      });
    },
    stable() {
      return queue.run(() => storage.set({ [CONNECTION_RECOVERY_KEY]: {
        schema: SCHEMA, attempts: 0, next_attempt_at: 0,
      } }));
    },
  });
}
