// One reader at a time. A new request supersedes the pending result and
// schedules one more read. Invalidation alone never starts work.
export function createLatestRefresh<T>({ read, publish, onError }: {
  read: () => Promise<T>;
  publish: (result: T) => void;
  onError?: (error: unknown) => void;
}) {
  let version = 0;
  let pending = false;
  let running: Promise<void> | null = null;

  async function drain() {
    try {
      while (pending) {
        pending = false;
        const current = version;
        let result: T;
        try {
          result = await read();
        } catch (error) {
          if (current !== version) continue;
          if (!onError) throw error;
          onError(error);
          continue;
        }
        if (current === version) publish(result);
      }
    } finally {
      running = null;
    }
  }

  return {
    refresh() {
      version++;
      pending = true;
      return running ??= Promise.resolve().then(drain);
    },
    invalidate() {
      version++;
      pending = false;
    },
  };
}
