import { SerialExecutor } from './operation-scope.mts';

export const CONNECTION_RECOVERY_KEY = 'companion_recovery_v1';
export const CONNECTION_RECONCILE_ALARM = 'ofca-agent-reconcile';
export const CONNECTION_RECONCILE_PERIOD_MINUTES = 1;
const SCHEMA = 'ofca-connection-recovery/v1';
const STORAGE_RETRY_MS = 60_000;
export const CONNECTION_STABLE_MS = 10_000;
export const CONNECTION_COOLDOWN_MS = 300_000;
export const CONNECTION_ATTEMPT_LIMIT = 6;

// A reservation can expire during a handshake, or fail before it is written.
export function connectionFailureDelay(remaining = 0) {
  return Number.isFinite(remaining) && remaining > 0 ? remaining : 1_000;
}

/** Shift impossible timestamps back once. Persist the correction so polling cannot renew a wait. */
export function recoveryClockSkewMs(timestamp: number, now: number, maxAheadMs = 0) {
  return Math.max(0, timestamp - now - maxAheadMs);
}

export function connectionRetryDelay(attempt: number, random = Math.random, baseMs = 1_000, maxMs = 60_000) {
  if (attempt >= CONNECTION_ATTEMPT_LIMIT) return CONNECTION_COOLDOWN_MS;
  const exponential = Math.min(maxMs, baseMs * 2 ** Math.max(0, attempt - 1));
  return Math.min(maxMs, Math.max(baseMs, Math.round(exponential * (0.8 + 0.4 * random()))));
}

const OFFLINE_DELAYS = [1_000, 2_000, 4_000, 8_000, 16_000, 45_000] as const;
const FOCUS_RETRY_MS = 5_000;

function offlineDelay(step: number) {
  const delay = OFFLINE_DELAYS[step - 1];
  if (delay === undefined) throw new RangeError('Invalid offline retry step');
  return delay;
}

export function affectsSurface(changes: object, area: string) {
  if (area !== 'local') return false;
  const keys = Object.keys(changes);
  return keys.length !== 1 || keys[0] !== CONNECTION_RECOVERY_KEY;
}

interface RecoveryState {
  offline_step?: number;
  schema: typeof SCHEMA;
  attempts: number;
  next_attempt_at: number;
}

function isRecoveryState(value: unknown): value is RecoveryState {
  return typeof value === 'object' && value !== null && ('offline_step' in value
    ? Object.keys(value).length === 4 && typeof value.offline_step === 'number'
      && Number.isInteger(value.offline_step) && value.offline_step >= 1 && value.offline_step <= OFFLINE_DELAYS.length
    : Object.keys(value).length === 3)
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
  let revision = 0;
  let fallback: { deadline: number; delay: number } | null = null;
  function pause(time: number, delay: number) {
    fallback = { deadline: time + delay, delay };
    return delay;
  }
  async function load() {
    const saved = (await storage.get([CONNECTION_RECOVERY_KEY]))[CONNECTION_RECOVERY_KEY];
    const time = now();
    if (fallback && time >= fallback.deadline) fallback = null;
    if (fallback) fallback.deadline -= recoveryClockSkewMs(fallback.deadline, time, fallback.delay);
    const localWait = fallback ? fallback.deadline - time : 0;
    if (!isRecoveryState(saved)) return { time, attempts: 0, step: 0, retryAfterMs: localWait };
    const step = saved.offline_step ?? 0;
    const skew = recoveryClockSkewMs(saved.next_attempt_at, time, step ? offlineDelay(step) : CONNECTION_COOLDOWN_MS);
    const next = saved.next_attempt_at - skew;
    if (skew) await storage.set({ [CONNECTION_RECOVERY_KEY]: { ...saved, next_attempt_at: next } });
    return { time, step, attempts: saved.attempts, retryAfterMs: Math.max(localWait, next - time) };
  }
  function delay(failed: boolean) {
    return queue.run(async () => {
      try {
        const { time, retryAfterMs } = await load();
        if (!failed || retryAfterMs > 0) return retryAfterMs;
        return pause(time, connectionFailureDelay());
      } catch {
        return pause(now(), STORAGE_RETRY_MS);
      }
    });
  }
  return Object.freeze({
    retryAfterMs: () => delay(false),
    afterFailure: () => delay(true),
    onFocus(current: () => boolean) {
      return queue.run(async () => {
        const { time, step, attempts, retryAfterMs } = await load();
        if (!step || !current()) return false;
        if (retryAfterMs === 0) return true;
        if (offlineDelay(step) - retryAfterMs < FOCUS_RETRY_MS) return false;
        await storage.set({ [CONNECTION_RECOVERY_KEY]: { schema: SCHEMA, attempts,
          offline_step: step, next_attempt_at: time } });
        return true;
      });
    },
    reserve() {
      return queue.run(async () => {
        const { time, step, attempts: previous, retryAfterMs } = await load();
        if (retryAfterMs) {
          throw Object.assign(new Error('Automatic connection recovery is cooling down'), {
            code: 'companion_recovery_backoff', retryAfterMs,
          });
        }
        const reservation = ++revision;
        // A completed circuit cooldown admits one new bounded sequence.
        const attempts = previous === CONNECTION_ATTEMPT_LIMIT ? 1 : previous + 1;
        try {
          await storage.set({ [CONNECTION_RECOVERY_KEY]: { schema: SCHEMA, attempts,
            next_attempt_at: time + connectionRetryDelay(attempts, random) } });
        } catch (error) {
          pause(now(), STORAGE_RETRY_MS);
          throw error;
        }
        // Only a known pre-open failure can replace this charge. Worker loss,
        // ambiguous failures and interrupted writes retain the original penalty.
        return (current: () => boolean) => queue.run(async () => {
          if (revision !== reservation || !current()) return;
          revision++;
          const offlineStep = Math.min(step + 1, OFFLINE_DELAYS.length);
          await storage.set({ [CONNECTION_RECOVERY_KEY]: { schema: SCHEMA, attempts: attempts - 1,
            offline_step: offlineStep, next_attempt_at: now() + offlineDelay(offlineStep) } });
        });
      });
    },
    stable() {
      return queue.run(() => {
        revision++;
        fallback = null;
        return storage.set({ [CONNECTION_RECOVERY_KEY]: { schema: SCHEMA, attempts: 0, next_attempt_at: 0 } });
      });
    },
  });
}
