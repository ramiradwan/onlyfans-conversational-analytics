import { isRecord } from '../contracts/values.mts';
import {
  type CaptureControlOwner,
  FOCUS_MESSAGE_TYPE,
  UI_STATUS_MESSAGE_TYPE,
  UI_HISTORY_CHOICE_MESSAGE_TYPE,
  UI_TRANSITION_MESSAGE_TYPE,
  UI_CLEAR_PREVIEW_MESSAGE_TYPE,
  UI_DELETE_LOCAL_DATA_MESSAGE_TYPE,
  UI_RELOAD_TABS_MESSAGE_TYPE,
  OBSERVER_STATE_TYPE,
  OBSERVER_REOPEN_TYPE,
} from '../contracts/browser.mts';
import type { ControlIdentity, CaptureCommand } from '../contracts/capture-control.mts';
import { CAPTURE_STATE_QUERY_TYPE, isPreviewEnvelope } from '../capture/envelopes.mts';
import type { ProvisioningIdentityBridge, SignedIn } from '../transport/provisioning-identity.mts';
import type { ActivationEvidenceStore } from './activation-evidence.mts';
import type { LegalConsentAuthorization } from './legal-consent-authorization.mts';
import type { PreviewMetricsStore } from './preview-metrics.mts';
import { DocumentObserverCoordinator } from './document-observer.mts';
import { allowsUiMessage } from './ui-surfaces.mts';
import { OperationScope, SerialExecutor } from './operation-scope.mts';
import { DELETE_INTENT_KEY } from './deletion-state.mts';
import { CONNECTION_RECONCILE_ALARM, CONNECTION_RECONCILE_PERIOD_MINUTES } from './recovery-backoff.mts';
import { ContentAttachment, type Scheduler } from './content-attachment.mts';
import { ConsentRuntime, type BindingAdapter, type Runtime } from './consent-runtime.mts';
import { CaptureControl } from './capture-control.mts';
import { finishDeletion } from './consent-deletion.mts';
import {
  type ConsentState, type ConsentMode, type ActiveMode, isActiveMode, fullCaptureMode,
  CONSENT_STORAGE_KEY, CONSENT_POLICY_REVISION, defaultConsentState, isConsentState, validatedState,
} from './consent-state.mts';
import {
  type ConsentStatus, type AuthorizationStatus, type RuntimeSummary,
  captureNotification, captureState, historyChoiceRevision, projectAuthorizationStatus, requestReport,
} from './consent-status.mts';

export {
  type ConsentState, type ConsentMode, type ConsentPhase,
  CONSENT_STORAGE_KEY, CONSENT_POLICY_REVISION, defaultConsentState,
} from './consent-state.mts';
export { CAPTURE_RECEIPT_KEY, type CaptureControlStatus } from './capture-control.mts';
export type { ConsentStatus, AuthorizationStatus } from './consent-status.mts';
export const ACTIVE_ACCOUNT_PARTITION_KEY = 'active_account_partition_v5';
export const PREVIEW_PRUNE_ALARM_NAME = 'ofca-preview-retention';

export interface ConsentControllerOptions {
  chromeApi?: typeof chrome;
  runtime: Runtime;
  adapter: BindingAdapter;
  provisioningIdentityBridge: Pick<ProvisioningIdentityBridge, 'register' | 'clearContexts'>
    & Partial<Pick<ProvisioningIdentityBridge, 'signedIn' | 'onAccountChange'>>;
  previewMetrics: Pick<PreviewMetricsStore, 'record' | 'summary' | 'clear' | 'prune' | 'drain'>;
  clearLocalData: () => Promise<unknown>;
  activeModeAuthorization: Pick<LegalConsentAuthorization, 'authorizeTransition' | 'authorizeResume' | 'reconcileActiveMode'>;
  captureScope?: OperationScope;
  legalScope?: OperationScope;
  controlQueue?: SerialExecutor;
  activationEvidenceStore?: Pick<ActivationEvidenceStore, 'close'> | null;
  runtimeSummary?: () => RuntimeSummary;
  hasSavedPairing?: () => Promise<boolean>;
  scheduler?: Scheduler;
  isConnected: () => boolean;
  captureControlOwner: () => CaptureControlOwner;
  now?: () => Date;
}

interface ModeOptions { evidenceEventId?: string | null }
export interface LegalOperation {
  assertCurrent: () => void;
  signal: AbortSignal;
  readConsent: () => Promise<ConsentState>;
  authorizationStatus: () => Promise<AuthorizationStatus>;
  status: () => Promise<ConsentStatus>;
  reconcile: () => Promise<void>;
  setMode: (mode: ActiveMode, options: ModeOptions) => Promise<ConsentStatus>;
}

function trustedContentSender(sender: chrome.runtime.MessageSender, chromeApi: typeof chrome) {
  if (sender?.id !== chromeApi.runtime.id || sender?.frameId !== 0) return false;
  try {
    return !!sender.url && new URL(sender.url).origin === 'https://onlyfans.com';
  } catch {
    return false;
  }
}

export class ConsentController {
  readonly chromeApi: typeof chrome;
  readonly runtime: Runtime;
  readonly adapter: BindingAdapter;
  readonly provisioningIdentityBridge: ConsentControllerOptions['provisioningIdentityBridge'];
  readonly previewMetrics: ConsentControllerOptions['previewMetrics'];
  private readonly clearLocalData: () => Promise<unknown>;
  private readonly activeModeAuthorization: ConsentControllerOptions['activeModeAuthorization'];
  private readonly runtimeSummary: () => RuntimeSummary;
  private readonly captureControlOwner: () => CaptureControlOwner;
  private readonly isConnected: () => boolean;
  private readonly now: () => Date;
  readonly captureScope: OperationScope;
  readonly legalScope: OperationScope;
  readonly controlQueue: SerialExecutor;
  private readonly activationEvidenceStore: Pick<ActivationEvidenceStore, 'close'> | null;
  private controlGeneration = 0;
  private controlAbort = new AbortController();
  private loaded = false;
  deletionPending = false;
  private revocationIncomplete = false;
  state = defaultConsentState();
  private initialization: Promise<this> | null = null;
  private registered = false;
  private readonly changeListeners = new Set<() => void>();
  readonly observer: DocumentObserverCoordinator;
  readonly attachment: ContentAttachment;
  private readonly lifecycle: ConsentRuntime;
  private readonly captureControl: CaptureControl;
  private readonly requestCaptureReport: () => void;
  private readonly messageListener = this.#onMessage.bind(this);
  private readonly storageListener = this.#onStorageChanged.bind(this);
  private readonly permissionListener = () => { void this.reconcile().catch(() => undefined); };
  private focusPending = false;
  private readonly alarmListener: (alarm: chrome.alarms.Alarm) => void;

  constructor({
    chromeApi = globalThis.chrome,
    runtime,
    adapter,
    provisioningIdentityBridge,
    previewMetrics,
    clearLocalData,
    activeModeAuthorization,
    captureScope = new OperationScope(),
    legalScope = new OperationScope(),
    controlQueue = new SerialExecutor(),
    activationEvidenceStore = null,
    runtimeSummary = () => ({}),
    hasSavedPairing = () => Promise.resolve(false),
    scheduler = globalThis,
    isConnected = () => false,
    captureControlOwner = () => 'unknown',
    now = () => new Date(),
  }: ConsentControllerOptions) {
    if (!chromeApi?.storage?.local || !chromeApi?.scripting || !chromeApi?.permissions) {
      throw new Error('Consent controller requires Chrome storage, scripting, and permissions');
    }
    if (!runtime?.start && !runtime?.wake) throw new Error('Consent controller requires Agent runtime');
    if (
      typeof adapter?.loadBrainBinding !== 'function'
      || typeof adapter?.clearBrainBinding !== 'function'
    ) {
      throw new Error('Consent controller requires the Agent storage adapter');
    }
    if (
      !previewMetrics?.record
      || !previewMetrics?.summary
      || !previewMetrics?.clear
      || !previewMetrics?.prune
    ) {
      throw new Error('Consent controller requires preview metrics');
    }
    if (typeof clearLocalData !== 'function') {
      throw new Error('Consent controller requires a local data cleaner');
    }
    if (
      typeof activeModeAuthorization?.authorizeTransition !== 'function'
      || typeof activeModeAuthorization?.authorizeResume !== 'function'
      || typeof activeModeAuthorization?.reconcileActiveMode !== 'function'
    ) {
      throw new Error('Consent controller requires explicit active-mode authorization');
    }
    this.chromeApi = chromeApi;
    this.runtime = runtime;
    this.adapter = adapter;
    this.provisioningIdentityBridge = provisioningIdentityBridge;
    this.previewMetrics = previewMetrics;
    this.clearLocalData = clearLocalData;
    this.activeModeAuthorization = activeModeAuthorization;
    this.runtimeSummary = runtimeSummary;
    this.isConnected = isConnected;
    this.captureControlOwner = captureControlOwner;
    this.now = now;
    this.captureScope = captureScope;
    this.legalScope = legalScope;
    this.controlQueue = controlQueue;
    this.activationEvidenceStore = activationEvidenceStore;
    this.observer = new DocumentObserverCoordinator({ chromeApi, scheduler, changed: () => this.changed(),
      signedIn: provisioningIdentityBridge.signedIn });
    this.attachment = new ContentAttachment(chromeApi, scheduler, this.observer);
    this.lifecycle = new ConsentRuntime({
      runtime, adapter, scheduler, hasSavedPairing, controlQueue,
      attachment: this.attachment,
      currentState: () => this.state,
      currentGeneration: () => this.controlGeneration,
      signal: () => this.controlAbort.signal,
      assertGeneration: generation => this.#assertGeneration(generation),
      canRecover: () => this.loaded && !this.deletionPending,
      reconcile: generation => this.#reconcileLocked(generation),
    });
    this.captureControl = new CaptureControl(chromeApi.storage.local,
      () => this.deletionPending ? null : this.state.consent_epoch);
    this.requestCaptureReport = captureNotification(runtime, scheduler, now);
    this.alarmListener = (alarm) => {
      if (alarm?.name === CONNECTION_RECONCILE_ALARM) {
        this.lifecycle.requestBindingRetry();
        if (this.phase === 'paused' && this.state.resume_mode === 'full' && !this.deletionPending) {
          void this.adapter.ensureControl?.().catch(() => undefined);
        }
        void (this.initialization ?? Promise.resolve()).then(async () => {
          const confirmed = async () => !this.deletionPending && this.state.mode === 'full'
            && await this.adapter.readingConfirmed?.() === true;
          // An alarm can start a fresh worker. The opening includes the app's acknowledgment.
          // The tabs are checked also while the app is closed.
          if (this.phase === 'identity' && !this.deletionPending && !await confirmed()) {
            await this.adapter.ensureControl?.().catch(() => undefined);
          }
          await this.observer.reconcileTabs(confirmed);
        }).catch(() => undefined);
        requestReport(runtime, { periodic: true });
      }
      if (alarm?.name === PREVIEW_PRUNE_ALARM_NAME) {
        void this.runLegalOperation(async ({ assertCurrent }) => {
          assertCurrent();
          await this.previewMetrics.prune();
        }).catch(() => undefined);
      }
    };
  }

  get phase() { return this.lifecycle.phase; }

  register() {
    if (this.registered) return;
    this.provisioningIdentityBridge.register();
    this.provisioningIdentityBridge.onAccountChange?.(() => this.observer.identityChanged());
    this.observer.start();
    this.chromeApi.runtime.onMessage.addListener(this.messageListener);
    this.chromeApi.storage.onChanged?.addListener(this.storageListener);
    this.chromeApi.permissions.onRemoved?.addListener(this.permissionListener);
    this.chromeApi.permissions.onAdded?.addListener(this.permissionListener);
    for (const event of ['onCreated', 'onRemoved', 'onUpdated', 'onReplaced'] as const) {
      this.chromeApi.tabs?.[event]?.addListener(() => this.requestCaptureReport());
    }
    this.chromeApi.alarms?.onAlarm?.addListener(this.alarmListener);
    const alarm = this.chromeApi.alarms?.create?.(PREVIEW_PRUNE_ALARM_NAME, {
      delayInMinutes: 1,
      periodInMinutes: 24 * 60,
    });
    alarm?.catch?.(() => undefined);
    // Startup can remain in identity mode longer than the connection cooldown.
    // Register the runtime's existing alarm before authenticated startup succeeds.
    void this.#ensureRecoveryAlarm().catch(() => undefined);
    this.registered = true;
  }

  async #ensureRecoveryAlarm() {
    const alarms = this.chromeApi.alarms;
    const existing = await alarms?.get?.(CONNECTION_RECONCILE_ALARM);
    if (existing?.periodInMinutes === CONNECTION_RECONCILE_PERIOD_MINUTES) return;
    await alarms?.create?.(CONNECTION_RECONCILE_ALARM, {
      delayInMinutes: CONNECTION_RECONCILE_PERIOD_MINUTES,
      periodInMinutes: CONNECTION_RECONCILE_PERIOD_MINUTES,
    });
  }

  async #recoverOnFocus() {
    await this.initialize();
    const generation = this.controlGeneration;
    const phase = this.phase;
    if (this.deletionPending || (phase !== 'full' && phase !== 'identity'
      && !(phase === 'paused' && this.state.resume_mode === 'full'))) return;
    if (!await this.adapter.retryOnFocus?.() || generation !== this.controlGeneration
      || this.deletionPending || phase !== this.phase) return;
    if (phase === 'identity') this.lifecycle.requestBindingRetry(true);
    else if (phase === 'paused') await this.adapter.ensureControl?.(true);
    else await this.runtime.wake();
  }

  #assertGeneration(generation: number) {
    if (generation !== this.controlGeneration) {
      throw Object.assign(new Error('stale_control'), { code: 'stale_control' });
    }
  }

  #invalidate(code: string, suspended = false) {
    this.controlGeneration += 1;
    this.lifecycle.cancelRetry();
    this.adapter.invalidate?.();
    this.controlAbort.abort(Object.assign(new Error(code), { code }));
    this.controlAbort = new AbortController();
    this.captureScope.close(code);
    this.observer.invalidate();
    // Stop published senders and cancel startup at the call boundary, before queue admission.
    if (!suspended) void this.lifecycle.suspend().catch(() => undefined);
    return this.controlGeneration;
  }

  async #loadStateLocked() {
    await this.chromeApi.storage.local.setAccessLevel?.({ accessLevel: 'TRUSTED_CONTEXTS' });
    if (!this.loaded) {
      const saved = await this.chromeApi.storage.local.get([CONSENT_STORAGE_KEY, DELETE_INTENT_KEY]);
      this.state = this.revocationIncomplete ? defaultConsentState() : validatedState(saved?.[CONSENT_STORAGE_KEY]);
      this.deletionPending = Object.hasOwn(saved ?? {}, DELETE_INTENT_KEY);
      this.loaded = true;
      if (!this.revocationIncomplete && saved?.[CONSENT_STORAGE_KEY] && JSON.stringify(saved[CONSENT_STORAGE_KEY]) !== JSON.stringify(this.state)) {
        await this.chromeApi.storage.local.set({ [CONSENT_STORAGE_KEY]: this.state });
      }
    }
    if (this.deletionPending) await this.#deleteLocalDataLocked(false);
  }

  initialize(): Promise<this> {
    if (this.initialization !== null) return this.initialization;
    this.register();
    const generation = this.controlGeneration;
    const attempt = this.controlQueue.run(async () => {
      await this.#loadStateLocked();
      this.#assertGeneration(generation);
      await this.previewMetrics.prune();
      await this.#reconcileLocked(generation);
      if (!this.legalScope.isOpen) this.legalScope.reopen();
      return this;
    });
    this.initialization = attempt;
    void attempt.catch(() => {
      if (this.initialization === attempt) this.initialization = null;
    });
    return attempt;
  }

  runLegalOperation<T>(work: (context: LegalOperation) => Promise<T>): Promise<T> {
    const generation = this.controlGeneration;
    if (this.deletionPending) return Promise.reject(Object.assign(new Error('delete_incomplete'), { code: 'delete_incomplete' }));
    return this.initialize().then(() => this.controlQueue.run(() => this.legalScope.run(async (lease) => {
      const assertCurrent = () => { lease.assertCurrent(); this.#assertGeneration(generation); };
      assertCurrent();
      return work({
        assertCurrent,
        signal: AbortSignal.any([lease.signal, this.controlAbort.signal]),
        readConsent: () => Promise.resolve(structuredClone(this.state)),
        authorizationStatus: () => this.#authorizationStatusLocked(),
        status: () => this.#statusLocked(),
        reconcile: () => this.#reconcileLocked(generation),
        setMode: (mode, options) => this.#setModeLocked(mode, options, generation),
      });
    })));
  }

  subscribe(listener: () => void) { this.changeListeners.add(listener); return () => this.changeListeners.delete(listener); }

  changed() { for (const listener of this.changeListeners) listener(); }

  allowsFullCapture() {
    return this.captureScope.isOpen && this.phase === 'full' && this.state.mode === 'full';
  }

  captureState() { return Promise.resolve(captureState(this)); }

  async #reconcileLocked(generation: number): Promise<void> {
    this.#assertGeneration(generation);
    this.captureScope.close('capture_reconcile');
    if (isActiveMode(this.state.mode)
      && !await this.activeModeAuthorization.reconcileActiveMode({
        mode: this.state.mode, state: structuredClone(this.state),
      })) {
      this.#assertGeneration(generation);
      this.state = {
        ...this.state,
        mode: 'paused',
        resume_mode: this.state.mode,
        consent_epoch: crypto.randomUUID(),
        updated_at: this.now().toISOString(),
      };
      await this.chromeApi.storage.local.set({ [CONSENT_STORAGE_KEY]: this.state });
    }
    const desired = await this.lifecycle.desiredPhase();
    this.#assertGeneration(generation);
    await this.captureScope.drain();
    this.#assertGeneration(generation);
    await this.lifecycle.applyPhase(desired, generation);
    this.#assertGeneration(generation);
    if (['preview', 'full'].includes(this.phase)) this.captureScope.reopen();
    await this.lifecycle.settled(generation);
    this.changed();
  }

  reconcile() {
    return this.#queueReconciliation(this.#invalidate('consent_reconcile'));
  }

  pairingCompleted() {
    // The companion has just authenticated and saved this connection. Use it to
    // start the runtime. A subsequent consent or identity change still fences it.
    return this.#queueReconciliation(this.controlGeneration);
  }

  #queueReconciliation(generation: number) {
    return this.controlQueue.run(async () => {
      await this.#loadStateLocked();
      return this.#reconcileLocked(generation);
    });
  }

  setMode(mode: string, options: ModeOptions = {}) {
    this.register();
    const generation = this.#invalidate(`consent_${mode}`);
    return this.controlQueue.run(async () => {
      await this.#loadStateLocked();
      return this.#setModeLocked(mode, options, generation);
    });
  }

  captureControlStatus(identity: ControlIdentity) {
    return this.captureControl.status(identity);
  }

  applyCaptureControl(command: unknown, identity: ControlIdentity, guard: () => void) {
    return this.captureControl.apply(command, identity, guard, {
      initialize: () => this.initialize(),
      serialize: work => this.controlQueue.run(work),
      invalidate: () => this.#invalidate('consent_scoped_capture'),
      transition: (captureCommand, generation) =>
        this.#setModeLocked(captureCommand.action, {}, generation, captureCommand),
      isCurrent: generation => generation === this.controlGeneration,
      changed: () => this.changed(),
    });
  }

  // A page cannot take ownership by closing the very channel it must check.
  // Leave the companion intact through queue admission and asynchronous checks.
  #uiTransition(mode: string) {
    if (mode === 'revoked') return this.setMode(mode);
    const generation = this.controlGeneration;
    return this.controlQueue.run(async () => {
      await this.#loadStateLocked();
      this.#assertGeneration(generation);
      if (isActiveMode(mode) && this.state.mode !== mode) throw new Error('Mode changed');
      return this.#setModeLocked(mode, {}, generation, undefined, true);
    });
  }

  #assertPageControl(mode: string) {
    if ((mode === 'pause' || mode === 'resume') && fullCaptureMode(this.state)
      && this.captureControlOwner() !== 'offline') throw new Error('Desktop control unavailable');
  }

  async #setModeLocked(
    mode: string, { evidenceEventId = null }: ModeOptions, generation: number, captureCommand?: CaptureCommand, fromPage = false,
  ): Promise<ConsentStatus> {
    this.#assertGeneration(generation);
    if (fromPage) this.#assertPageControl(mode);
    const currentState = structuredClone(this.state);
    let nextMode: ConsentMode;
    let resumeMode: ActiveMode | null = null;
    if (mode === 'pause') {
      if (!isActiveMode(this.state.mode)) {
        throw new Error('Only active analytics can be paused');
      }
      nextMode = 'paused';
      resumeMode = this.state.mode;
    } else if (mode === 'resume') {
      if (this.state.mode !== 'paused' || !isActiveMode(this.state.resume_mode)) {
        throw new Error('There is no paused consent to resume');
      }
      nextMode = this.state.resume_mode;
      const authorized = await this.activeModeAuthorization.authorizeResume({
        resumeMode: nextMode,
        currentState,
      });
      if (!authorized) throw Object.assign(new Error('Active analytics resume requires Legal mode-choice evidence'),
        captureCommand ? { code: 'capture_control_refused' } : {});
    } else if (isActiveMode(mode) || mode === 'revoked') {
      nextMode = mode;
    } else {
      throw new Error('Unsupported consent transition');
    }

    if (isActiveMode(nextMode) && mode !== 'resume') {
      const authorized = await this.activeModeAuthorization.authorizeTransition({
        currentState,
        requestedMode: nextMode,
        evidenceEventId,
      });
      if (!authorized) throw new Error('Active analytics requires Legal mode-choice evidence');
    }

    if (isActiveMode(nextMode) && !await this.attachment.hasPermission()) {
      throw Object.assign(new Error('OnlyFans access must be granted from setup'),
        captureCommand ? { code: 'capture_control_refused' } : {});
    }
    this.#assertGeneration(generation);
    if (fromPage) this.#assertPageControl(mode);
    this.captureScope.close('consent_transition');
    await this.lifecycle.suspend();
    await this.captureScope.drain();
    this.#assertGeneration(generation);
    if (fromPage) {
      try { this.#assertPageControl(mode); }
      catch (error) {
        await this.#reconcileLocked(generation);
        throw error;
      }
      generation = this.#invalidate(`consent_${mode}`, true);
    }
    const authorizationEventId = nextMode === 'revoked' ? null
      : evidenceEventId ?? this.state.authorization_event_id;
    const epochChanged = this.state.mode !== nextMode
      || this.state.authorization_event_id !== authorizationEventId;
    const nextState: ConsentState = {
      schema: 'ofca-consent/v2',
      mode: nextMode,
      resume_mode: resumeMode,
      policy_revision: CONSENT_POLICY_REVISION,
      updated_at: this.now().toISOString(),
      authorization_event_id: authorizationEventId,
      consent_epoch: epochChanged ? crypto.randomUUID() : this.state.consent_epoch,
    };
    if (captureCommand) {
      await this.captureControl.writeCandidate(captureCommand, nextState.consent_epoch, 'applied');
      this.#assertGeneration(generation);
    }
    this.state = nextState;
    let revoked = false;
    try {
      if (nextMode === 'revoked') revoked = await this.#saveRevocation(nextState);
      else await this.chromeApi.storage.local.set({ [CONSENT_STORAGE_KEY]: this.state });
      if (epochChanged) await this.provisioningIdentityBridge.clearContexts?.();
      await this.#reconcileLocked(generation);
      if (mode === 'full' && evidenceEventId && epochChanged) await this.observer.openPin().catch(() => undefined);
      if (epochChanged && nextMode === 'full') {
        await this.attachment.refreshIdentity(() => generation === this.controlGeneration && this.state.mode === 'full');
      }
    } finally {
      if (nextMode === 'revoked') await this.attachment.removePermissions();
    }
    if (nextMode === 'revoked' && !revoked) throw new Error('revocation_not_saved');
    return this.#statusLocked();
  }

  async #saveRevocation(next: ConsentState) {
    const storage = this.chromeApi.storage.local;
    try {
      await storage.set({ [CONSENT_STORAGE_KEY]: next });
      const saved = (await storage.get([CONSENT_STORAGE_KEY]))[CONSENT_STORAGE_KEY];
      if (isConsentState(saved) && saved.mode === 'revoked' && saved.consent_epoch === next.consent_epoch
        && saved.resume_mode === null && saved.authorization_event_id === null
        && saved.policy_revision === next.policy_revision && saved.updated_at === next.updated_at) {
        this.revocationIncomplete = false;
        return true;
      }
    } catch { /* Discard the obsolete choice below. */ }
    await this.#discardChoice();
    return false;
  }

  // A failed write must not leave the old active choice available on restart.
  // Removing this one key leaves the evidence and saved data in place.
  async #discardChoice() {
    this.state = defaultConsentState();
    this.revocationIncomplete = true;
    const storage = this.chromeApi.storage.local;
    try {
      await storage.remove([CONSENT_STORAGE_KEY]);
      this.revocationIncomplete = Object.hasOwn(await storage.get([CONSENT_STORAGE_KEY]), CONSENT_STORAGE_KEY);
    } catch { /* Keep capture off and allow another revocation attempt. */ }
  }

  deleteLocalData(retry = false) {
    if (!retry) {
      this.deletionPending = true;
      this.legalScope.close('delete_requested');
      this.#invalidate('delete_requested');
    }
    return this.controlQueue.run(async () => {
      // A retry from an older Settings page must never start another deletion.
      if (retry && !this.deletionPending) throw new Error('delete_not_pending');
      await this.#deleteLocalDataLocked(!retry);
      this.loaded = true;
      this.initialization = Promise.resolve(this);
      return this.#statusLocked();
    });
  }

  async #deleteLocalDataLocked(initialRequest: boolean) {
    this.captureScope.close('delete_requested');
    this.legalScope.close('delete_requested');
    this.deletionPending = true;
    this.state = defaultConsentState();
    await finishDeletion({
      storage: this.chromeApi.storage.local, state: this.state, now: this.now,
      observer: this.observer, lifecycle: this.lifecycle, attachment: this.attachment,
      captureScope: this.captureScope, legalScope: this.legalScope,
      previewMetrics: this.previewMetrics, activationEvidenceStore: this.activationEvidenceStore,
      adapter: this.adapter, clearContexts: () => this.provisioningIdentityBridge.clearContexts?.(),
      clearLocalData: this.clearLocalData,
    }).catch(async (error: unknown) => {
      if (initialRequest && isRecord(error) && error.code === 'delete_not_saved') {
        // No cleanup began. Stop access and recheck storage on the next read.
        await this.#discardChoice();
        await this.lifecycle.applyPhase('off').catch(() => undefined);
        await this.attachment.removePermissions().catch(() => undefined);
        this.deletionPending = false;
        this.loaded = false;
        this.initialization = null;
        this.changed();
        throw error;
      }
      if (isRecord(error) && error.code === 'delete_incomplete') throw error;
      throw Object.assign(new Error('delete_incomplete', { cause: error }), { code: 'delete_incomplete' });
    });
    this.revocationIncomplete = false;
    this.deletionPending = false;
    this.legalScope.reopen();
    this.changed();
  }

  async authorizationStatus(): Promise<AuthorizationStatus> {
    if (!this.loaded) await this.initialize();
    return this.controlQueue.run(() => this.#authorizationStatusLocked());
  }

  async status(): Promise<ConsentStatus> {
    if (!this.loaded) await this.initialize();
    return this.controlQueue.run(() => this.#statusLocked());
  }

  #reads() {
    return Promise.all([
      this.attachment.hasPermission(),
      this.chromeApi.permissions.contains({ permissions: ['webRequest'] }),
      this.provisioningIdentityBridge.signedIn?.(),
    ]);
  }

  #projectStatus([site, history, signedIn]: [boolean, boolean, SignedIn | undefined]) {
    return projectAuthorizationStatus(this, site, history, signedIn, this.isConnected(), this.runtimeSummary());
  }

  async #authorizationStatusLocked() {
    return this.#projectStatus(await this.#reads());
  }

  async #statusLocked(): Promise<ConsentStatus> {
    const [preview, reads] = await Promise.all([this.previewMetrics.summary(), this.#reads()]);
    return { ...this.#projectStatus(reads), preview, capture_control_owner: this.captureControlOwner(),
      ...(this.revocationIncomplete && { revocation_incomplete: true }) };
  }

  #onStorageChanged(changes: Record<string, chrome.storage.StorageChange>, areaName: string) {
    if (areaName === 'session' && Object.hasOwn(changes, ACTIVE_ACCOUNT_PARTITION_KEY)) {
      const partition = changes[ACTIVE_ACCOUNT_PARTITION_KEY];
      // Publishing the first unsealed partition completes the current binding;
      // it is not an account replacement. Resetting document identity here
      // would lose the observation that authorized this same-browser pairing.
      if (partition && typeof partition === 'object' && !Array.isArray(partition)
        && typeof partition.newValue === 'string' && partition.newValue.length > 0
        && (partition.oldValue === undefined || partition.oldValue === partition.newValue)) return;
      this.attachment.documentReset = true;
      void this.reconcile().catch(() => undefined);
    }
  }

  #onMessage(message: unknown, sender: chrome.runtime.MessageSender, sendResponse: (message: unknown) => void) {
    if (!isRecord(message)) return false;
    if (message.type === FOCUS_MESSAGE_TYPE) {
      if (Object.keys(message).length !== 1 || (!trustedContentSender(sender, this.chromeApi)
        && !allowsUiMessage(sender, message, this.chromeApi))) return false;
      if (!this.focusPending) {
        this.focusPending = true;
        void this.#recoverOnFocus().catch(() => undefined).finally(() => { this.focusPending = false; });
      }
      sendResponse({ ok: true });
      return false;
    }
    if (message.type === OBSERVER_STATE_TYPE) {
      sendResponse({ ok: this.observer.observe(message, sender) });
      return false;
    }
    if (message.type === 'ofca.capture.state.changed'
      || message.type === 'ofca.capture.queue.changed') {
      if (Object.keys(message).length !== 1 || !trustedContentSender(sender, this.chromeApi)) return false;
      if (typeof sender.tab?.id === 'number' && Number.isInteger(sender.tab.id)) void this.observer.refreshDrops(sender.tab.id);
      this.requestCaptureReport();
      return false;
    }
    if (message.type === CAPTURE_STATE_QUERY_TYPE && Object.keys(message).length === 1) {
      if (!trustedContentSender(sender, this.chromeApi)) return false;
      const ready = this.loaded && this.phase !== 'booting' ? Promise.resolve() : this.initialize();
      void ready.then(() => sendResponse({
        ok: true, mode: this.state.mode, consent_epoch: this.state.consent_epoch,
      }), () => sendResponse({ ok: false }));
      return true;
    }
    if (message.type === 'ofca.preview.delivery') {
      if (!trustedContentSender(sender, this.chromeApi)) return false;
      const generation = this.controlGeneration;
      void this.initialize().then(async () => {
        this.#assertGeneration(generation);
        if (!['preview', 'full'].includes(this.phase) || Object.keys(message).length !== 3
          || message.consent_epoch !== this.state.consent_epoch || !isPreviewEnvelope(message.envelope)) {
          sendResponse({ ok: false });
          return;
        }
        const observation = message.envelope.observation;
        await this.captureScope.run(({ assertCurrent }) => this.previewMetrics.record(
          observation, { assertCurrent },
        ));
        sendResponse({ ok: true });
      }).catch(() => sendResponse({ ok: false }));
      return true;
    }

    if (!allowsUiMessage(sender, message, this.chromeApi)) return false;
    if (message.type === UI_RELOAD_TABS_MESSAGE_TYPE) {
      sendResponse({ ok: false, code: 'reload_unsupported' });
      return false;
    }
    if (message.type === OBSERVER_REOPEN_TYPE && Object.keys(message).length === 1) {
      void this.initialize().then(() => this.observer.openPin(true)).then(() => this.status()).then(
        (status) => sendResponse({ ok: true, status }),
        () => sendResponse({ ok: false, code: 'attachment_unavailable' }),
      );
      return true;
    }
    if (message.type === UI_HISTORY_CHOICE_MESSAGE_TYPE && Object.keys(message).length === 1) {
      sendResponse({ ok: true, result: { revision: historyChoiceRevision(this) } });
      return false;
    }
    if (message.type === UI_STATUS_MESSAGE_TYPE && Object.keys(message).length === 1) {
      void this.status().then(
        (status) => sendResponse({ ok: true, status }),
        () => sendResponse({ ok: false, code: 'status_unavailable' }),
      );
      return true;
    }
    if (
      message.type === UI_TRANSITION_MESSAGE_TYPE
      && Object.keys(message).length === 2
      && typeof message.mode === 'string'
    ) {
      void this.#uiTransition(message.mode).then(
        (status) => sendResponse({ ok: true, status }),
        () => sendResponse({ ok: false, code: 'transition_rejected' }),
      );
      return true;
    }
    if (message.type === UI_CLEAR_PREVIEW_MESSAGE_TYPE && Object.keys(message).length === 1) {
      // A damaged snapshot can block initialization. Clear under the same
      // control queue before asking initialization to read the counts again.
      const generation = this.controlGeneration;
      void this.controlQueue.run(async () => {
        if (this.deletionPending) throw new Error('delete_incomplete');
        await this.#loadStateLocked();
        this.#assertGeneration(generation);
        await this.previewMetrics.clear();
      }).then(() => this.runLegalOperation(({ status }) => status())).then(
        (status) => sendResponse({ ok: true, status }),
        () => sendResponse({ ok: false, code: 'clear_failed' }),
      );
      return true;
    }
    if (message.type === UI_DELETE_LOCAL_DATA_MESSAGE_TYPE
      && (Object.keys(message).length === 1 || (Object.keys(message).length === 2 && message.retry === true))) {
      void this.deleteLocalData(message.retry === true).then(
        (status) => sendResponse({ ok: true, status }),
        (error: unknown) => sendResponse({ ok: false, code: isRecord(error) && error.code === 'delete_not_saved'
          ? 'delete_not_saved' : this.deletionPending ? 'delete_incomplete' : 'delete_failed' }),
      );
      return true;
    }
    return false;
  }
}
