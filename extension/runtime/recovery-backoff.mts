import { SerialExecutor } from './operation-scope.mts';

export const CONNECTION_RECOVERY_KEY = 'companion_recovery_v1';
export const CONNECTION_RECONCILE_ALARM = 'ofca-agent-reconcile';
export const CONNECTION_RECONCILE_PERIOD_MINUTES = 1;
const SCHEMA = 'ofca-connection-recovery/v1';
export const CONNECTION_STABLE_MS = 10_000;
export const CONNECTION_COOLDOWN_MS = 300_000;
export const CONNECTION_ATTEMPT_LIMIT = 6;

/** Shift impossible timestamps back once. Persist the correction so polling cannot renew a wait. */
export function recoveryClockSkewMs(timestamp: number, now: number, maxAheadMs = 0) {
  return Math.max(0, timestamp - now - maxAheadMs);
}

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
  async function load() {
    const saved = (await storage.get([CONNECTION_RECOVERY_KEY]))[CONNECTION_RECOVERY_KEY];
    const time = now();
    if (!isRecoveryState(saved)) return { time, attempts: 0, retryAfterMs: 0 };
    const skew = recoveryClockSkewMs(saved.next_attempt_at, time, CONNECTION_COOLDOWN_MS);
    const next = saved.next_attempt_at - skew;
    if (skew) await storage.set({ [CONNECTION_RECOVERY_KEY]: { ...saved, next_attempt_at: next } });
    return { time, attempts: saved.attempts, retryAfterMs: Math.max(0, next - time) };
  }
  return Object.freeze({
    retryAfterMs() {
      return queue.run(async () => (await load()).retryAfterMs);
    },
    reserve() {
      return queue.run(async () => {
        const { time, attempts: previous, retryAfterMs } = await load();
        if (retryAfterMs) {
          throw Object.assign(new Error('Automatic connection recovery is cooling down'), {
            code: 'companion_recovery_backoff', retryAfterMs,
          });
        }
        // A completed circuit cooldown admits one new bounded sequence.
        const attempts = previous === CONNECTION_ATTEMPT_LIMIT ? 1 : previous + 1;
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
