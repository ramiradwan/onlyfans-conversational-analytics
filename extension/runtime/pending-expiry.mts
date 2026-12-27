import { SerialExecutor } from './operation-scope.mts';

const ALARM = 'pending-message-expiry';
const RETRY_MS = 60_000;

// One alarm covers every account, even while capture is paused or the
// desktop cannot supply a key. The delivery path checks expiry independently.
export function watchPendingExpiry(
  alarms: typeof chrome.alarms,
  sweep: () => Promise<{ removed: number; nextExpiry: number | null }>,
  changed: () => void,
  now: () => number = Date.now,
) {
  const queue = new SerialExecutor();
  let scheduled = Infinity;
  async function schedule(when: number) {
    if (when >= scheduled) return;
    await alarms.create(ALARM, { when });
    scheduled = when;
  }
  function run(work: () => Promise<void>) {
    return queue.run(async () => {
      try {
        await work();
      } catch {
        await schedule(now() + RETRY_MS);
      }
    }).catch(() => {
      // On the next worker start the database is always checked again.
      console.error('[Conversation Analytics] Could not schedule pending message cleanup');
    });
  }
  function check() {
    return run(async () => {
      scheduled = Infinity;
      const { removed, nextExpiry } = await sweep();
      if (removed) changed();
      if (nextExpiry !== null) await schedule(Math.max(now(), nextExpiry));
    });
  }
  alarms.onAlarm.addListener(alarm => {
    if (alarm.name === ALARM) void check();
  });
  void check();
  return (expiresAt: number) => run(() => schedule(expiresAt));
}
