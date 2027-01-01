import { recoveryClockSkewMs } from '../runtime/recovery-backoff.mts';
import type { IngestionStorage } from './ingestion-types.mts';

export const SIGNER_REFRESH_BUDGET_KEY = 'signer-refresh-budget';
export const SIGNER_REFRESH_INTERVAL_MS = 15 * 60_000;
export const SIGNER_REFRESH_WINDOW_MS = 60 * 60_000;
export const SIGNER_REFRESH_LIMIT = 3;

function validReservations(stamps: number[]) {
  if (!Array.isArray(stamps) || stamps.length > SIGNER_REFRESH_LIMIT) return false;
  let earliest = 0;
  for (const stamp of stamps) {
    if (!Number.isSafeInteger(stamp) || stamp < earliest) return false;
    earliest = stamp + SIGNER_REFRESH_INTERVAL_MS;
  }
  return true;
}

/** Commit the encrypted account-local recovery budget before any browser side effect. */
export async function reserveSignerRecovery({ storage, creatorAccountId, browserSession, signal, now = Date.now }: {
  storage: IngestionStorage; creatorAccountId: string; browserSession?: string; signal?: AbortSignal; now?: () => number;
}) {
  signal?.throwIfAborted();
  const retryAfterMs = await storage.runTransaction('readwrite', ['credentials'], async (tx) => {
    const saved = await tx.get('credentials', SIGNER_REFRESH_BUDGET_KEY);
    if (typeof saved?.creator_account_id === 'string' && saved.creator_account_id.trim()
      && saved.creator_account_id !== creatorAccountId) {
      throw new Error('Signer refresh budget belongs to another account');
    }
    const stamps = saved?.key === SIGNER_REFRESH_BUDGET_KEY && saved.creator_account_id === creatorAccountId
      && saved.browserSession === browserSession && Object.keys(saved).length === (browserSession ? 4 : 3) && validReservations(saved.attempts) ? saved.attempts : [];
    const time = now();
    // Keep the spacing of earlier reservations when the newest one is in the future.
    const skew = recoveryClockSkewMs(stamps.at(-1) ?? time, time);
    const attempts = stamps.map(stamp => Math.max(0, stamp - skew))
      .filter(stamp => stamp > time - SIGNER_REFRESH_WINDOW_MS);
    const next = Math.max((attempts.at(-1) ?? -SIGNER_REFRESH_INTERVAL_MS) + SIGNER_REFRESH_INTERVAL_MS,
      attempts.length >= SIGNER_REFRESH_LIMIT ? (attempts[0] ?? 0) + SIGNER_REFRESH_WINDOW_MS : 0);
    signal?.throwIfAborted();
    if (time >= next) attempts.push(time);
    if (skew || time >= next) await tx.put('credentials', { key: SIGNER_REFRESH_BUDGET_KEY,
      creator_account_id: creatorAccountId, ...(browserSession && { browserSession }), attempts });
    return Math.max(0, next - time);
  });
  // Throwing inside the transaction would roll back the clock correction.
  if (retryAfterMs) throw Object.assign(new Error('Automatic platform refresh is cooling down'), {
    code: 'history_refresh_backoff', retryAfterMs,
  });
  // Cancellation after reservation still consumes a possible browser side effect.
  signal?.throwIfAborted();
}
