export function abortError(reason: unknown = 'History acquisition was cancelled') {
  const error = new Error(typeof reason === 'string' ? reason : 'History acquisition was cancelled');
  error.name = 'AbortError';
  return error;
}

export function awaitWithAbort<T>(value: Promise<T>, signal: AbortSignal) {
  signal.throwIfAborted();
  let listener: () => void;
  const aborted = new Promise<void>(resolve => {
    listener = resolve;
    signal.addEventListener('abort', listener, { once: true });
  }).then((): never => {
    // AbortSignal preserves arbitrary cancellation reasons, including null.
    signal.throwIfAborted();
    throw abortError();
  });
  return Promise.race([value, aborted])
    .finally(() => signal.removeEventListener('abort', listener));
}

// A status observer must never turn a completed read into a retry.
export function notifyHistoryStateChanged(observer: () => unknown) {
  try {
    void Promise.resolve(observer()).catch(() => undefined);
  } catch { /* Presentation is best effort. */ }
}
