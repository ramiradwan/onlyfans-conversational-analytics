import { assertOnlyFansTabCanRun, guardMainWorldDispatch } from './read-only-frozen-tab-guard.mjs';
import { reserveSignerRecovery } from './signer-refresh-budget.mjs';
import { executeTypedReadInPage, publicSigningError } from 'local-authenticated-read-connector/browser-signing';

const noOp = () => {};
const SIGNER_STATE_KEY = 'signer-state';

export function createAccountSigningPersistence(
  storage,
  creatorAccountId,
  credentialsStore = 'credentials',
) {
  const pendingSaves = new Set();
  const assertAccount = (record) => {
    if (
      typeof record !== 'object'
      || record === null
      || Array.isArray(record)
      || Object.keys(record).length !== 3
      || record.key !== SIGNER_STATE_KEY
      || record.creator_account_id !== creatorAccountId
      || typeof record.state !== 'object'
      || record.state === null
      || Array.isArray(record.state)
    ) {
      throw new Error('Stored signer state does not match its account partition');
    }
    return structuredClone(record.state);
  };
  return Object.freeze({
    async load() {
      const record = await storage.runTransaction(
        'readonly',
        [credentialsStore],
        (tx) => tx.get(credentialsStore, SIGNER_STATE_KEY),
      );
      return record === undefined ? null : assertAccount(record);
    },
    drain: () => Promise.allSettled([...pendingSaves]),
    async save(state) {
      if (typeof state !== 'object' || state === null || Array.isArray(state)) {
        throw new Error('Signer state must be an object');
      }
      const saved = storage.runTransaction(
        'readwrite',
        [credentialsStore],
        (tx) => tx.put(credentialsStore, {
          key: SIGNER_STATE_KEY,
          creator_account_id: creatorAccountId,
          state: structuredClone(state),
        }),
      );
      pendingSaves.add(saved);
      try { await saved; }
      finally { pendingSaves.delete(saved); }
    },
  });
}


function awaitSignerWork(promise, signal) {
  signal.throwIfAborted();
  return new Promise((resolve, reject) => {
    const abort = () => { signal.removeEventListener('abort', abort); reject(signal.reason); };
    signal.addEventListener('abort', abort, { once: true });
    Promise.resolve(promise).then(resolve, reject).finally(() => {
      signal.removeEventListener('abort', abort);
    });
  });
}

/** One provider owns the account signing document, including any save already entered on abort. */
export function createLazyAccountSigner({
  creatorAccountId, storage, chromeApi, factory, expectedIdentity, signal, parameterOwner = null, parameterContext = null,
}) {
  const persistence = createAccountSigningPersistence(storage, creatorAccountId);
  let owner = null;
  let construction = Promise.resolve();
  // Capture this scope before queue admission. A quick resume must never
  // admit an old waiter, even if it had not reached the provider yet.
  let admission = new AbortController();
  const operationScope = (caller) => {
    const scope = AbortSignal.any(caller ? [signal, admission.signal, caller] : [signal, admission.signal]);
    scope.throwIfAborted();
    return scope;
  };
  let proofDispatchGuard = null;
  const proofGuardedChrome = chromeApi == null ? chromeApi : new Proxy(chromeApi, {
    get(target, property, receiver) {
      if (property !== 'scripting') return Reflect.get(target, property, receiver);
      return new Proxy(target.scripting, {
        get(scripting, method, scriptingReceiver) {
          const value = Reflect.get(scripting, method, scriptingReceiver);
          if (method === 'executeScript') return async details => {
            if (details.world === 'MAIN' && details.func === executeTypedReadInPage
              && details.args?.[0]?.operation === 'identity' && proofDispatchGuard) await proofDispatchGuard();
            return value.call(scripting, details);
          };
          return typeof value === 'function' ? value.bind(scripting) : value;
        },
      });
    },
  });
  const identity = () => {
    const value = expectedIdentity();
    // Signer 0.2.0's absent-user-id bootstrap requires this exact string domain.
    if (typeof value !== 'string' || !/^[1-9][0-9]{0,255}$/.test(value)) {
      throw Object.assign(new Error('History acquisition requires an authorized platform creator ID'), {
        code: 'identity_required',
      });
    }
    return value;
  };
  const identityChanged = () => Object.assign(new Error('History signer identity changed'), {
    code: 'account_mismatch',
  });
  const resolveOwner = (requestedIdentity, operationSignal) => {
    const next = construction.then(async () => {
      operationSignal.throwIfAborted();
      if (identity() !== requestedIdentity) throw identityChanged();
      if (owner?.identity === requestedIdentity) return owner;
      owner?.controller.abort(identityChanged());
      owner = null;
      // A cancelled read can return before the signer's already-entered save settles.
      // A replacement store must load after that save, never race it with another cache.
      await persistence.drain();
      operationSignal.throwIfAborted();
      if (identity() !== requestedIdentity) throw identityChanged();
      const controller = new AbortController();
      const ownerSignal = AbortSignal.any([signal, controller.signal]);
      try {
        const provider = await factory({
          ...(parameterOwner === null ? {} : { parameterSource: await parameterOwner.source() }),
          creatorAccountId,
          chromeApi: guardMainWorldDispatch(proofGuardedChrome, { signal: ownerSignal }),
          persistence,
          reserveRecovery: (requestSignal) => reserveSignerRecovery({
            storage, creatorAccountId, signal: requestSignal
              ? AbortSignal.any([ownerSignal, requestSignal]) : ownerSignal,
          }),
          captureMode: 'observe-only',
          expectedIdentity: requestedIdentity,
          signal: AbortSignal.any([ownerSignal, operationSignal]),
        });
        if (operationSignal.aborted && publicSigningError(operationSignal.reason).failure_code === 'operator_paused') provider.pause?.();
        operationSignal.throwIfAborted();
        if (identity() !== requestedIdentity) throw identityChanged();
        owner = { identity: requestedIdentity, provider, controller, signal: ownerSignal, pendingRevision: null };
        return owner;
      } catch (error) {
        controller.abort(error);
        throw error;
      }
    });
    construction = next.then(() => undefined, () => undefined);
    return awaitSignerWork(next, operationSignal);
  };
  return Object.freeze({
    parameterOwner,
    get paused() { return admission.signal.aborted; },
    pause() {
      if (admission.signal.aborted) return;
      const current = admission;
      // The provider cancels its own work. The outer scope also covers
      // preparation, refresh, helper recovery and work waiting in our queues.
      current.abort(Object.assign(new Error('History paused'), { code: 'operator_paused' }));
      if (admission === current) owner?.provider.pause?.();
    },
    resume() {
      signal.throwIfAborted();
      if (!admission.signal.aborted) return;
      const requestedIdentity = identity();
      parameterContext?.assertCurrent();
      if (owner?.identity === requestedIdentity) owner.provider.resume?.();
      else if (owner) {
        // Never resume the previous identity, even after a second switch.
        owner.controller.abort(identityChanged());
        owner = null;
      }
      admission = new AbortController();
    },
    async blockedReason() {
      if (admission.signal.aborted) return 'operator_paused';
      const current = owner;
      if (!current || signal.aborted || current.identity !== expectedIdentity()) return null;
      const status = await current.provider.status?.();
      if (signal.aborted || current !== owner || current.identity !== expectedIdentity()) return null;
      if (admission.signal.aborted || status?.readiness?.operator_paused) return 'operator_paused';
      // Use this provider's dependency, never another account's pending work.
      return status?.parameters?.state === 'unsupported_engine' ? 'software_update_required' : null;
    },
    async prepare({ signal: callerSignal, parameterWait = null, reserveProof = null } = {}) {
      const operationSignal = operationScope(callerSignal);
      if (parameterOwner === null) return true;
      const context = { ...parameterContext, signal: operationSignal };
      const persisted = await persistence.load();
      operationSignal.throwIfAborted();
      const activeRevision = persisted?.active?.config?.source_revision;
      let allowRecovery = true;
      const withdrawnActivation = async (error, revision) => {
        if (!['parameters_pending', 'parameters_unavailable'].includes(error?.code) || revision !== activeRevision
          || persisted?.active?.proof_policy_version !== 3 || typeof persisted.active.summary?.activation_document !== 'string') return false;
        const source = await parameterOwner.source();
        return source.inspect(revision) === 'not_published';
      };
      if (!parameterWait) {
        try { await parameterOwner.refresh(context, activeRevision); }
        catch (error) {
          if (!await withdrawnActivation(error, activeRevision)) throw error;
          allowRecovery = false;
        }
      }
      let pendingProvider = null;
      if (parameterWait) {
        try {
          if (parameterWait.reason === 'parameters_pending' && owner?.pendingRevision === parameterWait.needed_revision
            && owner?.identity === identity()) pendingProvider = owner;
          if (!await parameterOwner.prepareWait(context, parameterWait, { providerPending: pendingProvider !== null })) return false;
          if (pendingProvider) allowRecovery = false;
        } catch (error) {
          // Only a formerly proved activation may inspect browser-owned document
          // identity for replacement. A freshly observed missing revision stays
          // a dependency and never borrows an older available mapping.
          if (!await withdrawnActivation(error, parameterWait.needed_revision)) throw error;
          allowRecovery = false;
        }
      }
      return parameterOwner.operation(context, async (_source, operation) => {
        const state = await persistence.load();
        const requestedIdentity = identity();
        const current = await resolveOwner(requestedIdentity, operationSignal);
        if (pendingProvider && current !== pendingProvider) throw identityChanged();
        if (pendingProvider && current.pendingRevision !== parameterWait.needed_revision) return false;
        operation.revision = current.pendingRevision ?? state?.active?.config?.source_revision ?? null;
        proofDispatchGuard = async () => {
          operationSignal.throwIfAborted(); context.assertCurrent();
          if (reserveProof && !await reserveProof()) throw Object.assign(new Error('Signing proof allowance unavailable'), { code: 'history_allowance_exhausted' });
          operationSignal.throwIfAborted(); context.assertCurrent();
        };
        try {
          await current.provider.prepare?.({ signal: operationSignal, allowRecovery,
            recheckPending: current.pendingRevision !== null });
          operationSignal.throwIfAborted();
          current.pendingRevision = null;
        } catch (error) {
          operationSignal.throwIfAborted();
          if (publicSigningError(error).failure_code === 'parameters_pending') current.pendingRevision = operation.revision;
          throw error;
        }
        finally { proofDispatchGuard = null; }
        operationSignal.throwIfAborted();
        if (identity() !== requestedIdentity) throw identityChanged();
        return true;
      });
    },
    async refreshParameters({ force = false } = {}) {
      if (parameterOwner === null || admission.signal.aborted) return;
      const operationSignal = operationScope();
      const state = await persistence.load();
      operationSignal.throwIfAborted();
      await parameterOwner.refresh({ ...parameterContext, signal: operationSignal }, state?.active?.config?.source_revision, { force });
    },
    async read(request) {
      const { reserveProof = null, reservedIdentity = false, ...providerRequest } = request;
      const operationSignal = operationScope(request.signal);
      const requestedIdentity = identity();
      const current = await resolveOwner(requestedIdentity, operationSignal);
      const readSignal = AbortSignal.any([operationSignal, current.signal]);
      readSignal.throwIfAborted();
      await assertOnlyFansTabCanRun(chromeApi);
      readSignal.throwIfAborted();
      const perform = async () => {
        let identityCredit = reservedIdentity ? 1 : 0;
        proofDispatchGuard = async () => {
          readSignal.throwIfAborted(); parameterContext?.assertCurrent();
          if (identityCredit > 0) identityCredit--;
          else if (reserveProof && !await reserveProof()) throw Object.assign(new Error('Signing identity allowance unavailable'), { code: 'history_allowance_exhausted' });
          readSignal.throwIfAborted(); parameterContext?.assertCurrent();
        };
        try { return await current.provider.read({ ...providerRequest,
          ...(parameterOwner === null ? {} : { refreshMode: 'never' }), signal: readSignal }); }
        finally { proofDispatchGuard = null; }
      };
      const result = parameterOwner === null ? await perform()
        : await parameterOwner.operation({ ...parameterContext, signal: readSignal }, perform);
      readSignal.throwIfAborted();
      if (identity() !== requestedIdentity) throw identityChanged();
      return result;
    },
  });
}

export class AgentRuntime {
  constructor({
    initialize,
    registerWakeListeners,
    onStartupError = noOp,
    resolveBindingFingerprint = null,
    onBindingMatched = null,
  }) {
    if (typeof initialize !== 'function') throw new Error('Agent runtime initializer is required');
    if (typeof registerWakeListeners !== 'function') {
      throw new Error('Agent runtime wake-listener registrar is required');
    }
    this.initialize = initialize;
    this.registerWakeListeners = registerWakeListeners;
    this.onStartupError = onStartupError;
    this.resolveBindingFingerprint = resolveBindingFingerprint;
    this.onBindingMatched = onBindingMatched;
    this.transport = null;
    this.configuration = null;
    this.history = null;
    this.startupPromise = null;
    this.startupAbort = null;
    this.bindingResolution = null;
    this.startupGeneration = 0;
    this.removeWakeListeners = null;
    this.listenersRegistered = false;
    this.bindingFingerprint = null;
    this.drain = null;
    this.wakeListener = () => {
      void this.wake().catch(() => undefined);
    };
  }

  registerListeners() {
    if (this.listenersRegistered) return;
    this.removeWakeListeners = this.registerWakeListeners(this.wakeListener) ?? null;
    this.listenersRegistered = true;
  }

  start() {
    this.registerListeners();
    return this.wake();
  }

  async suspend() {
    const pendingStartup = this.startupPromise;
    this.startupGeneration += 1;
    this.startupAbort?.abort(Object.assign(new Error('runtime_suspended'), {
      code: 'runtime_suspended',
    }));
    this.startupAbort = null;

    const transport = this.transport;
    const history = this.history;
    const drain = this.drain;
    this.drain = null;
    this.transport = null;
    this.configuration = null;
    this.history = null;
    this.bindingFingerprint = null;
    this.startupPromise = null;
    history?.stop?.();
    transport?.stop?.();
    this.removeWakeListeners?.();
    this.removeWakeListeners = null;
    this.listenersRegistered = false;
    await Promise.allSettled([pendingStartup, this.bindingResolution, drain?.()]);
  }

  wake() {
    if (this.bindingResolution !== null) return this.bindingResolution;
    if (this.transport !== null) {
      if (this.resolveBindingFingerprint !== null) {
        const transport = this.transport;
        const generation = this.startupGeneration;
        const signal = this.startupAbort?.signal;
        const attempt = Promise.resolve(this.resolveBindingFingerprint({ signal })).then(async (resolution) => {
          signal?.throwIfAborted();
          if (this.transport !== transport || generation !== this.startupGeneration) {
            throw Object.assign(new Error('stale_runtime'), { code: 'stale_runtime' });
          }
          const fingerprint = typeof resolution === 'object' && resolution !== null
            ? resolution.fingerprint
            : resolution;
          if (fingerprint !== this.bindingFingerprint) {
            const stale = this.transport;
            const staleHistory = this.history;
            const drain = this.drain;
            this.drain = null;
            this.transport = null;
            this.configuration = null;
            this.history = null;
            this.bindingFingerprint = null;
            staleHistory?.stop?.();
            stale.stop?.();
            try {
              await stale.outbox?.invalidateAccountEpoch?.();
            } finally {
              this.startupAbort?.abort(Object.assign(new Error('account_changed'), { code: 'account_changed' }));
              this.startupAbort = null;
              await drain?.();
            }
            if (generation !== this.startupGeneration) throw new Error('stale_runtime');
            this.bindingResolution = null;
            return this.wake();
          }
          await this.onBindingMatched?.(this.transport, resolution);
          signal?.throwIfAborted();
          return this.#reconcileTransport();
        }).catch((error) => {
          if (error?.code === 'companion_recovery_backoff') return { retryAfterMs: error.retryAfterMs };
          throw error;
        });
        this.bindingResolution = attempt;
        void attempt.finally(() => {
          if (this.bindingResolution === attempt) this.bindingResolution = null;
        }).catch(() => undefined);
        return attempt;
      }
      return Promise.resolve(this.#reconcileTransport());
    }
    if (this.startupPromise !== null) return this.startupPromise;

    const generation = ++this.startupGeneration;
    const controller = new AbortController();
    this.startupAbort = controller;
    const attempt = Promise.resolve().then(() => this.#initialize(generation, controller));
    this.startupPromise = attempt;
    void attempt.then(
      () => {
        if (this.startupPromise === attempt) this.startupPromise = null;
      },
      () => {
        if (this.startupPromise === attempt) this.startupPromise = null;
      },
    );
    return attempt;
  }

  #reconcileTransport() {
    if (this.transport !== null) {
      try {
        if (typeof this.transport.reconcileConnection === 'function') {
          this.transport.reconcileConnection();
        } else {
          this.transport.ensureConnected();
        }
        void this.history?.wake().catch((error) => this.onStartupError(error));
      } catch (error) {
        return Promise.reject(error);
      }
      return this.transport;
    }
    throw new Error('Agent transport is unavailable');
  }

  async #initialize(generation, controller) {
    let components = null;
    try {
      controller.signal.throwIfAborted();
      components = await this.initialize({ signal: controller.signal });
      controller.signal.throwIfAborted();
      if (generation !== this.startupGeneration) {
        const error = new Error('stale_startup');
        error.code = 'stale_startup';
        throw error;
      }
      if (typeof components?.transport?.start !== 'function') {
        throw new Error('Agent runtime initializer did not provide a transport');
      }
      this.drain = components.drain ?? null;
      this.configuration = components.configuration ?? null;
      this.history = components.history ?? null;
      this.transport = components.transport;
      this.bindingFingerprint = components.bindingFingerprint ?? null;
      this.transport.start();
      return this.transport;
    } catch (error) {
      components?.history?.stop?.();
      components?.transport?.stop?.();
      if (generation === this.startupGeneration) {
        this.transport = null;
        this.configuration = null;
        this.history = null;
        this.bindingFingerprint = null;
      }
      const cancelled = controller.signal.aborted;
      controller.abort(error);
      await components?.drain?.();
      if (error?.code === 'companion_recovery_backoff') return { retryAfterMs: error.retryAfterMs };
      if (!cancelled) this.onStartupError(error);
      throw error;
    }
  }
}
