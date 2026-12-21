export interface OperationLease {
  readonly signal: AbortSignal;
  readonly assertCurrent: () => void;
}

function scopeError(code: string) {
  return Object.assign(new Error(code), { code });
}

export class OperationScope {
  #controller = new AbortController();
  #open = false;
  #pending = new Set<Promise<unknown>>();

  get isOpen() {
    return this.#open;
  }

  reopen() {
    if (this.#pending.size !== 0) {
      throw new Error('Cannot reopen operation scope before pending work drains');
    }
    this.#controller = new AbortController();
    this.#open = true;
  }

  close(code = 'operation_cancelled') {
    this.#open = false;
    if (!this.#controller.signal.aborted) {
      this.#controller.abort(scopeError(code));
    }
  }

  run<T>(work: (lease: OperationLease) => T | Promise<T>): Promise<T> {
    if (typeof work !== 'function') throw new TypeError('Operation scope work is required');
    if (!this.#open) {
      return Promise.reject(scopeError('scope_closed'));
    }

    const controller = this.#controller;
    const lease = Object.freeze({
      signal: controller.signal,
      assertCurrent: () => {
        controller.signal.throwIfAborted();
        if (!this.#open || controller !== this.#controller) {
          throw scopeError('stale_operation');
        }
      },
    });

    const operation = Promise.resolve().then(async () => {
      lease.assertCurrent();
      const result = await work(lease);
      lease.assertCurrent();
      return result;
    });
    this.#pending.add(operation);
    const remove = () => this.#pending.delete(operation);
    void operation.then(remove, remove);
    return operation;
  }

  async drain() {
    await Promise.allSettled([...this.#pending]);
  }
}

export class SerialExecutor {
  #tail: Promise<unknown> = Promise.resolve();

  async drain() {
    await this.#tail;
  }

  run<T>(work: () => T | Promise<T>): Promise<T> {
    if (typeof work !== 'function') throw new TypeError('Serial executor work is required');
    const operation = this.#tail.then(work);
    this.#tail = operation.catch(() => undefined);
    return operation;
  }
}
