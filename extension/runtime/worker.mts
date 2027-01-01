import { affectsSurface } from './recovery-backoff.mts';
import { readAgentDiagnosticSnapshot } from './agent-diagnostic-snapshot.mts';
import { createWorkerParameterOwner } from './signing-parameters.mts';
import { openCreatorAccount } from './creator-navigation.mts';
import { createSurfaceOpener, registerSurfaceNavigation } from './ui-surfaces.mts';
import { registerDesktopPort } from './desktop-port.mts';
import { tabChangeSource } from './tab-change-source.mts';
import { createBrowserTaskOwner } from './browser-task-owner.mts';
import { createBrowserAuth } from './browser-auth.mts';
import { observePopupCreation, observePopupLifecycle, observePopupRemoval, observeSignInStage, stageBegin, stageFlush, stageMark } from './sign-in-timing.mts';
import { createPairedBrowserTasks } from './paired-browser-tasks.mts';
import { onboardingHostedOrigin } from './onboarding-release-config.mts';
import { registerOnboardingWorkspace } from './onboarding-entry.mts';
import { retireSetupTransfer } from './setup-transfer-retirement.mts';
import { applyControl, openBrowserControl, createSurfaceReporter } from './browser-surface.mts';
import { createObserverSigningProvider } from './observer-signer.mts';
import { createCompanionClient } from './companion-client.mts';
import { CaptureDiagnostics } from '../transport/read-only-capture-ingestion.mts';
import { DeliveryCaptureIngestionService } from '../transport/read-only-delivery-capture-ingestion.mts';
import { createAccountBoundCaptureMessageBridge } from '../transport/account-bound-capture-bridge.mts';
import { createProvisioningIdentityBridge } from '../transport/provisioning-identity.mts';
import { ConsentController } from './consent-controller.mts';
import { PreviewMetricsStore } from './preview-metrics.mts';
import { clearExtensionLocalData } from './local-data.mts';
import { OperationScope, SerialExecutor } from './operation-scope.mts';
import { watchPendingExpiry } from './pending-expiry.mts';
import { ActivationEvidenceStore } from './activation-evidence.mts';
import { LegalActivationController } from './legal-activation-controller.mts';
import { LegalConsentAuthorization } from './legal-consent-authorization.mts';
import { legalReleaseBindings } from './legal-release-bindings.mts';
import type { AgentRuntime } from '../transport/agent-runtime-core.mts';
import type { RuntimeOptions } from '../transport/read-only-agent-runtime.mts';
import type { ReadOnlyAgentWebSocketClient } from '../transport/read-only-agent-websocket.mts';
import type { accountDatabaseName, expirePendingBodies } from '../transport/read-only-indexeddb-ingestion-storage.mts';
import type { createProvisioningCompanionGuard } from './provisioning-companion-guard.mts';

interface WorkerVariant {
  createRuntime(options: Omit<RuntimeOptions, 'ingestionStorageFactory' | 'outboxFactory'>): AgentRuntime;
  SocketClient: typeof ReadOnlyAgentWebSocketClient;
  accountDatabaseName: typeof accountDatabaseName;
  expirePendingBodies: typeof expirePendingBodies;
  provisioningGuard?: typeof createProvisioningCompanionGuard;
}

export function startWorker(variant: WorkerVariant) {
  let lastStartupErrorCode: string | null = null;
  // Delivery progress changes often; open pages re-read at most once a second.
  let deliverySignalTimer: number | null = null;
  const signalDeliveryProgress = () => {
    if (deliverySignalTimer !== null) return;
    deliverySignalTimer = setTimeout(() => { deliverySignalTimer = null; companionClient.notifySurfaces(); }, 1_000);
  };
  const companionClient = createCompanionClient({
    accountDatabaseName: variant.accountDatabaseName,
    allowsFull: () => consentController?.state.mode === 'full',
    hasPermission: () => consentController.attachment.hasPermission(),
    readinessConsentEpoch: () => consentController?.state.consent_epoch ?? null,
    allowsControl: () => (consentController?.phase === 'paused' && consentController.state.resume_mode === 'full')
      || (consentController?.phase === 'identity' && consentController.state.mode === 'full'),
    onControl: (action): unknown => action.startsWith('browser.open.')
      ? openBrowserControl(action, { openSurface, openCreatorAccount }) : applyControl(consentController, action),
    onBrowserTask: (payload, controls) => pairedBrowserTasks.run(payload, controls),
    onBrowserTaskEnd: end => pairedBrowserTasks.end(end),
    onBrowserTaskWaiting: (kind, value) => browserAuth.waiting(kind, value),
    readFullPresentationIntent: account => onboarding.fullPresentationIntent(account),
    readCaptureControlStatus: identity => consentController.captureControlStatus(identity),
    onCaptureControl: (command, identity, guard) => consentController.applyCaptureControl(command, identity, guard),
    detectedAccountId: () => provisioningIdentityBridge.currentAccountId(),
  });
  const chromeAdapter = companionClient.adapter;
  const signingParameterOwner = createWorkerParameterOwner({ chromeApi: chrome, resolver: (request, controls) =>
    companionClient.configAdapter.resolveSigningParameters(request, controls) });
  const captureDiagnostics = new CaptureDiagnostics((diagnostic) => {
    console.warn('[Conversation Analytics] capture observation dropped', diagnostic);
  });
  const scheduleExpiry = watchPendingExpiry(chrome.alarms, variant.expirePendingBodies, signalDeliveryProgress);
  const agentRuntime = variant.createRuntime({
    chromeAdapter,
    onPendingExpiry(deadline) {
      void scheduleExpiry(deadline);
      signalDeliveryProgress();
    },
    parameterOwner: signingParameterOwner,
    chromeApi: chrome,
    configHttpFactory: () => companionClient.configAdapter,
    onConfigurationChanged: () => companionClient.notifySurfaces(),
    onHistoryStateChanged: () => surfaceReporter.changed(),
    catchupRpc: (...args) => companionClient.configAdapter.catchupRpc(...args),
    captureState: () => consentController.captureState(),
    transportFactory: (options) => new variant.SocketClient({
      ...options,
      webSocketFactory: companionClient.webSocketFactory,
      onSession: (...values) => { options.onSession?.(...values); companionClient.notifySurfaces(); },
      onSessionLost: (...values) => { options.onSessionLost?.(...values); companionClient.notifySurfaces(); },
      onIngestAcknowledged: (...values) => { options.onIngestAcknowledged?.(...values); signalDeliveryProgress(); },
      onIngestRejected: (...values) => { options.onIngestRejected?.(...values); signalDeliveryProgress(); },
    }),
    signerFactory: (options) => createObserverSigningProvider(options, { observer: consentController.observer }),
    onStartupError: (error) => {
      lastStartupErrorCode = error instanceof Error && 'code' in error && error.code === 'incompatible_ingestion_storage'
        ? error.code : 'startup_failed';
      console.error('[Conversation Analytics] local Agent startup failed; a later consented wake will retry');
    },
  });
  const captureScope = new OperationScope();
  const controlQueue = new SerialExecutor();

  const provisioningIdentityBridge = createProvisioningIdentityBridge({
    currentConsent: () => consentController?.state,
    ensureReady: () => consentController.initialize(),
    allowsIdentity: () => consentController?.state.mode === 'full'
      && ['identity', 'full'].includes(consentController.phase),
  });
  const provisioningCompanionGuard = variant.provisioningGuard?.({
    chromeApi: chrome,
    companionClient,
    configuredPlatformIdentity: () => agentRuntime.configuration?.activeDocument
      ?.history_acquisition?.authorized_platform_creator_id ?? null,
  });
  if (!provisioningCompanionGuard) {
    provisioningIdentityBridge.onAuthorityInvalidated(() => companionClient.invalidate());
  }
  const captureIngestion = new DeliveryCaptureIngestionService({
    runtime: agentRuntime,
    diagnostics: captureDiagnostics,
  });
  const captureMessageBridge = createAccountBoundCaptureMessageBridge({
    ingestion: captureIngestion,
    runtime: agentRuntime,
    provisioningIdentityBridge,
    allowsCapture: () => consentController?.allowsFullCapture() === true,
    diagnostics: captureDiagnostics,
    operationScope: captureScope,
    currentConsent: () => consentController?.state,
    ensureReady: () => consentController.initialize(),
  });

  const previewMetrics = new PreviewMetricsStore({ storage: chrome.storage.local });
  const activationEvidenceStore = new ActivationEvidenceStore({
    softwareVersion: chrome.runtime.getManifest().version,
  });
  const legalConsentAuthorization = new LegalConsentAuthorization({
    evidenceStore: activationEvidenceStore,
    bindings: legalReleaseBindings,
  });

  let agentWorkerInstanceId: string | null = null;

  function runtimeSummary() {
    const transport = agentRuntime.transport;
    const durableMeta = transport?.outbox?.meta ?? null;
    if (transport !== null && agentWorkerInstanceId === null) agentWorkerInstanceId = crypto.randomUUID();
    if (transport !== null) lastStartupErrorCode = null;
    return {
      runtime_ready: transport !== null,
      socket_open: transport?.socket?.readyState === WebSocket.OPEN,
      pending_entries: durableMeta?.outbox_count ?? null,
      pending_expires_at: durableMeta?.pending_expires_at ?? null,
      missing_message_count: durableMeta?.missing_message_count ?? 0,
      captured_chats: durableMeta?.entity_counts?.chats ?? 0,
      captured_messages: durableMeta?.entity_counts?.messages ?? 0,
      startup_error_code: lastStartupErrorCode,
      history_error_code: agentRuntime.history?.historyErrorCode?.() ?? null,
      capture_drop_counts: captureDiagnostics.snapshot(),
      transport_state: transport?.session
        ? 'authenticated'
        : transport?.socket?.readyState === WebSocket.OPEN
          ? 'authenticating'
          : 'disconnected',
    };
  }

  const consentController: ConsentController = new ConsentController({
    chromeApi: chrome,
    runtime: agentRuntime,
    adapter: chromeAdapter,
    provisioningIdentityBridge,
    previewMetrics,
    clearLocalData: async () => {
      const result = await onboarding.clearLocalData(clearExtensionLocalData);
      lastStartupErrorCode = null;
      return result;
    },
    activeModeAuthorization: legalConsentAuthorization,
    captureScope,
    controlQueue,
    activationEvidenceStore,
    runtimeSummary,
    hasSavedPairing: () => companionClient.hasSavedPairing(),
    isConnected: () => companionClient.connected,
    captureControlOwner: () => companionClient.captureControlOwner(),
  });

  const legalActivationController = new LegalActivationController({
    chromeApi: chrome,
    consentController,
    evidenceStore: activationEvidenceStore,
    bindings: legalReleaseBindings,
  });

  function legalActivationAuditSnapshot(): Promise<unknown> {
    return Promise.resolve<unknown>(legalActivationController.exportAuditTrail());
  }
  Object.defineProperty(globalThis, '__OFCA_LEGAL_ACTIVATION_AUDIT__', {
    configurable: false,
    enumerable: false,
    value: legalActivationAuditSnapshot,
    writable: false,
  });

  function agentDiagnosticSnapshot(alarmName?: string) {
    return readAgentDiagnosticSnapshot({
      agentRuntime, chromeApi: chrome, consentController, companionClient, captureDiagnostics, ...(alarmName && { alarmName }),
      getWorkerInstanceId: () => agentWorkerInstanceId,
    });
  }
  Object.defineProperty(globalThis, '__OFCA_AGENT_DIAGNOSTIC_SNAPSHOT__', {
    configurable: false,
    enumerable: false,
    value: agentDiagnosticSnapshot,
    writable: false,
  });

  provisioningCompanionGuard?.register();
  captureMessageBridge.register();
  legalActivationController.register();
  consentController.register();
  companionClient.registerPopup({
    onPaired: () => consentController.pairingCompleted(),
    onForget: () => consentController.reconcile(),
  });
  companionClient.onRevoked(() => consentController.reconcile());
  const onboarding = registerOnboardingWorkspace({ chromeApi: chrome, consentController, identityBridge: provisioningIdentityBridge });
  void consentController.initialize().catch(() => undefined);

  retireSetupTransfer({ chromeApi: chrome });
  const openLegacySurface = createSurfaceOpener(chrome);
  const openSurface = (request: { surface: string; section?: string; presentation?: string }) => request.surface === 'setup' ? onboarding.open(request) : openLegacySurface(request);
  registerSurfaceNavigation(chrome, openSurface);

  // The same change events feed open pages, the desktop port, and the browser
  // state that Brain shows in the desktop app.
  const surfaceReporter = createSurfaceReporter({
    companion: companionClient,
    relevant: () => consentController?.state.mode === 'full'
      || (consentController?.state.mode === 'paused' && consentController.state.resume_mode === 'full'),
    readState: async () => ({
      ...await legalActivationController.authorizationSnapshot(),
      historyErrorCode: agentRuntime.history?.historyErrorCode?.() ?? null,
    }),
  });
  const signalSurfaces = () => { companionClient.notifySurfaces(); surfaceReporter.changed(); };
  consentController.subscribe(signalSurfaces);
  chrome.storage.onChanged.addListener((changes, area) => { if (affectsSurface(changes, area)) surfaceReporter.changed(); });
  void consentController.initialize().then(() => surfaceReporter.changed(), () => undefined);
  chrome.permissions?.onAdded?.addListener(signalSurfaces);
  chrome.permissions?.onRemoved?.addListener(signalSurfaces);
  chrome.tabs?.onUpdated?.addListener((_tabId, changeInfo) => {
    if (changeInfo?.status !== 'complete') return;
    signalSurfaces();
    // Chromium can publish "complete" just before the newly injected content
    // bridge answers status. One bounded follow-up keeps event-driven surfaces
    // accurate without restoring periodic polling.
    setTimeout(signalSurfaces, 500);
  });
  provisioningIdentityBridge.onAccountChange(signalSurfaces);

  const browserAuth = createBrowserAuth({ chromeApi: chrome, hostedOrigin: onboardingHostedOrigin, onRemoved: observePopupRemoval, onLifecycle: observePopupLifecycle, onCreated: observePopupCreation, onStage: observeSignInStage });
  const browserTaskOwner = createBrowserTaskOwner({ chromeApi: chrome, onboarding,
    authorizationSnapshot: () => legalActivationController.authorizationSnapshot(),
    identityBridge: provisioningIdentityBridge, openCreatorAccount, authentication: browserAuth });
  const pairedBrowserTasks = createPairedBrowserTasks({ owner: browserTaskOwner, authentication: browserAuth });
  const desktopPort = registerDesktopPort({
    chromeApi: chrome,
    authentication: browserAuth,
    companion: companionClient,
    owner: browserTaskOwner,
    onPaired: () => consentController.pairingCompleted(),
    stages: { begin: stageBegin, mark: stageMark, flush: stageFlush },
    changeSources: [
      Object.assign((changed: () => void) => consentController.subscribe(changed), { label: 'consent' }),
      Object.assign((changed: () => void) => provisioningIdentityBridge.onAccountChange(changed), { label: 'account' }),
      Object.assign((changed: () => void) => {
        const listener = (changes: object, area: string) => { if (affectsSurface(changes, area)) changed(); };
        chrome.storage.onChanged.addListener(listener);
        return () => chrome.storage.onChanged.removeListener(listener);
      }, { label: 'storage' }),
      tabChangeSource(chrome),
    ],
  });
  desktopPort.register();

  return {
    companionClient, chromeAdapter, signingParameterOwner, captureDiagnostics, agentRuntime, captureScope,
    controlQueue, provisioningIdentityBridge, captureIngestion, captureMessageBridge, previewMetrics,
    activationEvidenceStore, legalConsentAuthorization, legalActivationController,
    legalActivationAuditSnapshot, agentDiagnosticSnapshot, onboarding, browserAuth, browserTaskOwner,
    pairedBrowserTasks, desktopPort, consentController, provisioningCompanionGuard,
  };
}
