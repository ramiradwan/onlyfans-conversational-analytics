import { CatchupCoordinator, coordinateAcquisition } from './catchup-coordinator.mjs';
import {
  AtomicConfigActivator,
  ReadOnlyAgentConfigClient,
} from './read-only-agent-config-client.mjs';
import { READ_ONLY_CAPABILITIES } from '../protocol/read-only.mjs';
import { DurableIngestOutbox } from './read-only-durable-outbox.mjs';
import { HistoryAcquisitionCoordinator } from './read-only-history-coordinator.mjs';
import { createReadOnlyIndexedDbIngestionStorage } from './read-only-indexeddb-ingestion-storage.mjs';
import { createLifecycleStorage } from '../runtime/lifecycle-storage.mjs';
import { AgentRuntime, createLazyAccountSigner } from './agent-runtime-core.mjs';

export function createReadOnlyAgentRuntime(options = {}) {
  const workerInstanceId = crypto.randomUUID();
  const chromeApi = options.chromeApi ?? globalThis.chrome;
  const extensionVersion = options.extensionVersion ?? chromeApi.runtime.getManifest().version;
  const chromeAdapter = options.chromeAdapter;
  if (!chromeAdapter || typeof options.configHttpFactory !== 'function' || typeof options.transportFactory !== 'function') {
    throw new Error('Authenticated companion adapters are required');
  }
  const ingestionStorageFactory = options.ingestionStorageFactory
    ?? ((storageOptions) => createReadOnlyIndexedDbIngestionStorage(undefined, storageOptions));
  const outboxFactory = options.outboxFactory ?? ((outboxOptions) => new DurableIngestOutbox(outboxOptions));
  const configActivatorFactory = options.configActivatorFactory ?? (() => new AtomicConfigActivator());
  const configHttpFactory = options.configHttpFactory;
  const configClientFactory = options.configClientFactory ?? ((configOptions) => new ReadOnlyAgentConfigClient(configOptions));
  const transportFactory = options.transportFactory;
  const historyCoordinatorFactory = options.historyCoordinatorFactory
    ?? ((historyOptions) => new HistoryAcquisitionCoordinator(historyOptions));
  const signerFactory = options.signerFactory ?? null;
  const resolveBinding = (context = {}) => (
    options.creatorAccountId && options.authTicket
      ? { creatorAccountId: options.creatorAccountId, installationId: options.installationId,
          authTicket: options.authTicket, storageKey: options.storageKey }
      : chromeAdapter.loadBrainBinding(context)
  );
  const bindingFingerprint = (binding) => JSON.stringify([binding.installationId, binding.creatorAccountId]);
  return new AgentRuntime({
    registerWakeListeners: (listener) => chromeAdapter.onWake(listener),
    onStartupError: options.onStartupError,
    resolveBindingFingerprint: async (context) => {
      const binding = await resolveBinding(context);
      return { fingerprint: bindingFingerprint(binding), authTicket: binding.authTicket };
    },
    onBindingMatched: (transport, resolution) => transport.replaceAuthTicket?.(resolution.authTicket),
    initialize: async ({ signal }) => {
      signal.throwIfAborted();
      const binding = await resolveBinding({ signal });
      signal.throwIfAborted();
      const { creatorAccountId, authTicket } = binding;
      if (options.ingestionStorageFactory === undefined && !binding.storageKey) {
        throw new Error('Brain-unsealed Full-mode encryption key is required');
      }
      const reconnectAuthTicket = typeof chromeAdapter.loadReconnectAuthTicket === 'function'
        ? await chromeAdapter.loadReconnectAuthTicket(creatorAccountId, { signal }) : null;
      signal.throwIfAborted();
      const agentInstallationId = typeof chromeAdapter.loadAgentInstallationId === 'function'
        ? await chromeAdapter.loadAgentInstallationId()
        : (await chromeAdapter.loadAgentIdentity()).agentInstallationId;
      signal.throwIfAborted();
      const rawStorage = ingestionStorageFactory({ creatorAccountId, installationId: binding.installationId,
        encryptionKey: binding.storageKey });
      const accountStorage = createLifecycleStorage(rawStorage, signal);
      const durableOutbox = outboxFactory({ storage: accountStorage, creatorAccountId });
      const ingestionState = await durableOutbox.initialize();
      signal.throwIfAborted();
      const identity = {
        agentInstallationId,
        agentStreamId: ingestionState.agent_stream_id,
        lastAcknowledgedSourceSeq: ingestionState.acknowledged_source_seq,
        appliedConfigRevision: ingestionState.applied_config_revision,
        accountEpoch: ingestionState.account_epoch,
      };
      let transport = null;
      let history = null;
      let lazySigner = null;
      const configuration = configClientFactory({
        signal,
        identity,
        capabilities: READ_ONLY_CAPABILITIES,
        creatorAccountId,
        http: configHttpFactory(),
        persistence: durableOutbox,
        activator: configActivatorFactory(),
        reportApplied: (report) => {
          if (signal.aborted) return false;
          history?.syncHistoryPolicy?.();
          const sent = transport?.sendConfigApplied(report) ?? false;
          options.onConfigurationChanged?.();
          void history?.wake('observing').catch(() => undefined);
          return sent;
        },
        onUnauthorized: () => transport?.stop(),
      });
      await configuration.initialize();
      signal.throwIfAborted();
      if (signerFactory !== null) {
        lazySigner = createLazyAccountSigner({
          parameterOwner: options.parameterOwner,
          parameterContext: {
            creatorAccountId, installationId: binding.installationId, agentInstallationId, signal,
            configAuthTicket: () => configuration.configAuthTicket,
            assertCurrent: () => {
              signal.throwIfAborted();
              if (!transport?.session || transport.session.creator_account_id !== creatorAccountId
                || transport.session.agent_installation_id !== agentInstallationId
                || configuration.configAuthTicket == null) throw new Error('Signing parameter account authority ended');
            },
          },
          creatorAccountId,
          storage: accountStorage,
          chromeApi,
          factory: signerFactory,
          expectedIdentity: () => configuration.activeDocument?.history_acquisition?.authorized_platform_creator_id,
          signal,
        });
        history = historyCoordinatorFactory({
          outbox: durableOutbox,
          signer: lazySigner,
          configuration: () => configuration.activeDocument,
          onStateChanged: options.onHistoryStateChanged,
          onPageCommitted: () => {
            if (!signal.aborted) return transport?.flushOutbox?.();
          },
          session: () => transport?.session == null ? null : { ...transport.session, applied_config_revision: identity.appliedConfigRevision },
        });
      }
      if (history && options.catchupRpc && options.captureState) {
        history = coordinateAcquisition(history, new CatchupCoordinator({
          outbox: durableOutbox, signer: history.signer,
          configuration: () => configuration.activeDocument,
          onStateChanged: options.onHistoryStateChanged,
          session: () => transport?.session == null ? null : { ...transport.session,
            agent_installation_id: agentInstallationId, applied_config_revision: identity.appliedConfigRevision },
          rpc: options.catchupRpc, captureState: options.captureState, workerInstanceId,
        }));
      }
      signal.throwIfAborted();
      transport = transportFactory({
        identity,
        capabilities: [...READ_ONLY_CAPABILITIES, 'history.catchup.v1', 'signing.parameters.v1'],
        creatorAccountId,
        authTicket,
        reconnectAuthTicket,
        extensionVersion,
        signal,
        persistReconnectAuthTicket: typeof chromeAdapter.saveReconnectAuthTicket === 'function'
          ? (ticket, configAuthTicket, controls = {}) => chromeAdapter.saveReconnectAuthTicket({
              creatorAccountId, authTicket: ticket, configAuthTicket, agentInstallationId,
            }, { ...controls, signal: controls.signal ? AbortSignal.any([signal, controls.signal]) : signal }) : undefined,
        persistence: durableOutbox,
        outbox: durableOutbox,
        configClient: configuration,
        health: () => configuration.healthSummary(),
        onSession: () => {
          if (signal.aborted) return;
          history?.syncHistoryPolicy?.();
          void Promise.resolve(lazySigner?.refreshParameters({ force: true })).catch(() => undefined)
            .then(() => history?.wake('admission')).catch(() => undefined);
        },
        onConfigAvailable: options.onConfigurationChanged,
        onSessionLost: () => history?.cancelCurrent?.('Agent session ended'),
        onIngestAcknowledged: (payload) => { if (!signal.aborted) void history?.onIngestAcknowledged?.(payload)?.catch?.(() => undefined); },
      });
      signal.throwIfAborted();
      return { transport, configuration, history, drain: async () => { await options.parameterOwner?.suspend(); await options.parameterOwner?.drain(); await accountStorage.drain(); }, bindingFingerprint: bindingFingerprint(binding) };
    },
  });
}
