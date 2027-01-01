import type { AgentRuntime } from '../transport/agent-runtime-core.mts';
import { isActiveMode, type ConsentPhase, type ConsentState } from './consent-state.mts';
import type { ContentAttachment, Scheduler } from './content-attachment.mts';
import type { SerialExecutor } from './operation-scope.mts';
import { connectionFailureDelay } from './recovery-backoff.mts';

export type Runtime = Pick<AgentRuntime, 'configuration' | 'transport' | 'history' | 'start' | 'wake' | 'suspend'>;
export interface BindingAdapter {
  bindingRetryAfterMs?(failed: boolean): Promise<number | null>;
  onAccountChange?(listener: () => void): void;
  retryOnFocus?(): Promise<boolean>;
  readingConfirmed?(): Promise<boolean>;
  ensureControl?(focused?: boolean): Promise<void>;
  invalidate?: () => void;
  loadBrainBinding(options: { signal: AbortSignal }): Promise<unknown>;
  clearBrainBinding(): Promise<unknown>;
}

interface LifecycleOptions {
  runtime: Runtime;
  adapter: BindingAdapter;
  attachment: ContentAttachment;
  scheduler: Scheduler;
  hasSavedPairing: () => Promise<boolean>;
  controlQueue: SerialExecutor;
  currentState: () => ConsentState;
  currentGeneration: () => number;
  signal: () => AbortSignal;
  assertGeneration: (generation: number) => void;
  canRecover: () => boolean;
  reconcile: (generation: number) => Promise<void>;
}

// Only the serialized consent coordinator may enter a phase. A binding timer
// or alarm schedules another check under the same queue and generation.
export class ConsentRuntime {
  private readonly options: LifecycleOptions;
  private bindingRetryTimer: number | null = null;
  private bindingRetryAttempt = 0;
  private bindingAlarmPending: Promise<void> | null = null;
  phase: ConsentPhase = 'booting';

  constructor(options: LifecycleOptions) {
    this.options = options;
    options.adapter.onAccountChange?.(() => {
      // The account can arrive while the initial binding check is settling.
      const generation = options.currentGeneration();
      void options.controlQueue.run(() => this.#retryBinding(generation, false)).catch(() => undefined);
    });
  }

  cancelRetry() {
    if (this.bindingRetryTimer !== null) this.options.scheduler.clearTimeout(this.bindingRetryTimer);
    this.bindingRetryTimer = null;
    this.bindingRetryAttempt = 0;
  }

  async #hasBrainBinding(refreshGeneration?: number) {
    try {
      if (refreshGeneration !== undefined) {
        await this.options.attachment.refreshIdentity(() => this.#canRetryBinding(refreshGeneration));
        if (!this.#canRetryBinding(refreshGeneration)) return false;
      }
      const delay = await this.options.adapter.bindingRetryAfterMs?.(false);
      if (delay !== undefined && delay !== 0) return false;
      await this.options.adapter.loadBrainBinding({ signal: this.options.signal() });
      return true;
    } catch {
      return false;
    }
  }

  async desiredPhase(): Promise<ConsentPhase> {
    if (!isActiveMode(this.options.currentState().mode)) return this.options.currentState().mode;
    if (!await this.options.attachment.hasPermission()) return 'permission_required';
    if (this.options.currentState().mode === 'preview') return 'preview';
    return await this.#hasBrainBinding() ? 'full' : 'identity';
  }

  async suspend() {
    // Close read and commit permission before an asynchronous state report.
    // A resumed consent initializes a fresh account-bound runtime.
    const history = this.options.runtime.history;
    history?.pause?.();
    if (history && 'reportCaptureState' in history) {
      try { await history.reportCaptureState(); } catch {}
    }
    if (typeof this.options.runtime.suspend === 'function') {
      await this.options.runtime.suspend();
      return;
    }
    this.options.runtime.history?.stop?.();
    this.options.runtime.transport?.stop?.();
  }

  async applyPhase(desired: ConsentPhase, generation = this.options.currentGeneration()) {
    const priorPhase = this.phase;
    this.phase = 'transitioning';

    if (desired !== 'full') await this.suspend();

    let effective = desired;
    if (desired === 'full') {
      try {
        if (typeof this.options.runtime.start === 'function') await this.options.runtime.start();
        else await this.options.runtime.wake();
      } catch {
        effective = 'identity';
      }
    }

    this.options.assertGeneration(generation);
    this.phase = effective;
    const scriptMode = (isActiveMode(effective) || effective === 'identity') ? effective : null;
    try {
      await this.options.attachment.sync(scriptMode, this.options.currentState(),
        () => generation === this.options.currentGeneration());
      this.options.assertGeneration(generation);
    } catch (error) {
      this.phase = isActiveMode(desired)
        ? (priorPhase === 'booting' ? 'unavailable' : priorPhase)
        : 'unavailable';
      throw error;
    }
  }
  async settled(generation: number) {
    void this.options.runtime.history?.wake?.('observing')?.catch(() => undefined);
    await this.#scheduleBindingRetry(generation);
  }

  async #scheduleBindingRetry(generation: number) {
    if (generation !== this.options.currentGeneration() || this.phase !== 'identity'
      || this.options.currentState().mode !== 'full' || this.bindingRetryTimer !== null) return;
    let paired = false;
    try { paired = await this.options.hasSavedPairing(); } catch { /* No confirmed pairing. */ }
    // A storage event or consent transition may invalidate us during the status read.
    if (!paired || generation !== this.options.currentGeneration()) return;
    const remaining = await this.options.adapter.bindingRetryAfterMs?.(true);
    if (!this.#canRetryBinding(generation)) return;
    if (remaining === null || this.bindingRetryAttempt >= 9) return;
    this.bindingRetryAttempt += 1;
    this.bindingRetryTimer = this.options.scheduler.setTimeout(() => {
      if (generation !== this.options.currentGeneration()) return;
      this.bindingRetryTimer = null;
      return this.options.controlQueue.run(() => this.#retryBinding(generation)).catch(() => undefined);
    }, connectionFailureDelay(remaining));
  }

  #canRetryBinding(generation: number) {
    return this.options.canRecover() && generation === this.options.currentGeneration()
      && this.phase === 'identity' && this.options.currentState().mode === 'full';
  }

  requestBindingRetry(focused = false) {
    const generation = this.options.currentGeneration();
    if (!this.#canRetryBinding(generation) || this.bindingAlarmPending !== null) return;
    if (this.bindingRetryTimer !== null) {
      if (!focused) return;
      this.options.scheduler.clearTimeout(this.bindingRetryTimer);
      this.bindingRetryTimer = null;
    }
    const retry = this.options.controlQueue.run(async () => {
      if (this.bindingRetryTimer === null) await this.#retryBinding(generation);
    });
    this.bindingAlarmPending = retry;
    const settled = () => {
      if (this.bindingAlarmPending === retry) this.bindingAlarmPending = null;
    };
    void retry.then(settled, settled);
  }

  async #retryBinding(generation: number, refresh = true) {
    if (!this.#canRetryBinding(generation)) return;
    let paired = false;
    try { paired = await this.options.hasSavedPairing(); } catch { /* No confirmed pairing. */ }
    if (!paired || !this.#canRetryBinding(generation) || !await this.options.attachment.hasPermission()) return;
    if (!this.#canRetryBinding(generation)) return;
    // The companion owns its persisted connection budget. Probing never clears it
    // or invalidates the connection being established.
    const bound = await this.#hasBrainBinding(refresh ? generation : undefined);
    if (!this.#canRetryBinding(generation)) return;
    if (bound) await this.options.reconcile(generation);
    else await this.#scheduleBindingRetry(generation);
  }
}
