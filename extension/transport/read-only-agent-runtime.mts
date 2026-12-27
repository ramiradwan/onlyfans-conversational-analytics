import { CatchupCoordinator, coordinateAcquisition } from './catchup-coordinator.mts';
import {
  AtomicConfigActivator,
  ReadOnlyAgentConfigClient,
} from './read-only-agent-config-client.mts';
import { READ_ONLY_CAPABILITIES, READ_ONLY_HELLO_CAPABILITIES } from '../contracts/capabilities.mts';
import { DurableIngestOutbox } from './read-only-durable-outbox.mts';
import { HistoryAcquisitionCoordinator } from './read-only-history-coordinator.mts';
import { createReadOnlyIndexedDbIngestionStorage } from './read-only-indexeddb-ingestion-storage.mts';
import { createLifecycleStorage } from '../runtime/lifecycle-storage.mts';
import { AgentRuntime, createLazyAccountSigner } from './agent-runtime-core.mts';

import type { IngestAckPayload } from '../protocol/types.mts';
import type { ConfigOptions } from './read-only-agent-config-client.mts';
import type { SocketOptions, ReadOnlyAgentWebSocketClient } from './read-only-agent-websocket.mts';
import type { IngestionRows, IngestionStorage } from './ingestion-types.mts';
import type { StorageOptions } from './read-only-indexeddb-ingestion-storage.mts';
import type { HistoryCoordinatorOptions } from './read-only-history-coordinator.mts';
import type { CatchupCoordinatorOptions } from './catchup-coordinator.mts';
import type { LazyAccountSignerOptions } from './agent-runtime-core.mts';

interface Binding {
  creatorAccountId: string;
  authTicket: string;
  installationId?: string | undefined;
  storageKey?: StorageOptions['encryptionKey'];
}

interface BindingAdapter {
  onWake(listener: () => void): () => void;
  loadBrainBinding(context: { signal?: AbortSignal }): Promise<Binding>;
  loadAgentInstallationId?(): Promise<string>;
  loadAgentIdentity(): Promise<{ agentInstallationId: string }>;
  loadReconnectAuthTicket?(accountId: string, controls: { signal: AbortSignal }): Promise<string | null>;
  saveReconnectAuthTicket?(credential: {
    creatorAccountId: string; authTicket: string; configAuthTicket: string; agentInstallationId: string;
  }, controls: { signal: AbortSignal; assertCurrent: () => void }): Promise<unknown>;
}

interface Variant<Rows extends IngestionRows> {
  ingestionStorageFactory: (options: StorageOptions) => IngestionStorage<Rows>;
  outboxFactory: (options: { creatorAccountId: string; storage: IngestionStorage<Rows> }) => DurableIngestOutbox;
  configClientFactory: (options: ConfigOptions) => ReadOnlyAgentConfigClient;
  capabilities: NonNullable<ConfigOptions['capabilities']>;
  helloCapabilities: NonNullable<SocketOptions['capabilities']>;
}

type History = (HistoryAcquisitionCoordinator | ReturnType<typeof coordinateAcquisition>) & {
  onIngestAcknowledged?(payload: IngestAckPayload): void | Promise<void>;
};
type FactoryOptions = Omit<SocketOptions, 'webSocketFactory'>;
export interface RuntimeOptions<Rows extends IngestionRows = IngestionRows> extends Partial<Binding> {
  chromeApi?: typeof chrome;
  extensionVersion?: string;
  chromeAdapter: BindingAdapter;
  configHttpFactory: () => ConfigOptions['http'];
  transportFactory: (options: FactoryOptions) => ReadOnlyAgentWebSocketClient;
  ingestionStorageFactory?: Variant<Rows>['ingestionStorageFactory'];
  outboxFactory?: Variant<Rows>['outboxFactory'];
  configActivatorFactory?: () => AtomicConfigActivator;
  configClientFactory?: Variant<Rows>['configClientFactory'];
  historyCoordinatorFactory?: (options: HistoryCoordinatorOptions) => HistoryAcquisitionCoordinator;
  signerFactory?: LazyAccountSignerOptions['factory'];
  parameterOwner?: LazyAccountSignerOptions['parameterOwner'];
  catchupRpc?: CatchupCoordinatorOptions['rpc'];
  captureState?: CatchupCoordinatorOptions['captureState'];
  onConfigurationChanged?: () => void;
  onHistoryStateChanged?: () => void;
  onPendingExpiry?: (expiresAt: number) => void;
  onStartupError?: (error: unknown) => void;
}

export function createReadOnlyAgentRuntime(options: RuntimeOptions) {
  return composeAgentRuntime(options, {
    ingestionStorageFactory: settings => createReadOnlyIndexedDbIngestionStorage(undefined, settings),
    outboxFactory: settings => new DurableIngestOutbox(settings),
    configClientFactory: settings => new ReadOnlyAgentConfigClient(settings),
    capabilities: READ_ONLY_CAPABILITIES,
    helloCapabilities: READ_ONLY_HELLO_CAPABILITIES,
  });
}

export function composeAgentRuntime<Rows extends IngestionRows>(options: RuntimeOptions<Rows>, variant: Variant<Rows>) {
  const workerInstanceId = crypto.randomUUID();
  const chromeApi = options.chromeApi ?? globalThis.chrome;
  const extensionVersion = options.extensionVersion ?? chromeApi.runtime.getManifest().version;
  const chromeAdapter = options.chromeAdapter;
  if (!chromeAdapter || typeof options.configHttpFactory !== 'function' || typeof options.transportFactory !== 'function') {
    throw new Error('Authenticated companion adapters are required');
  }
  const {
    ingestionStorageFactory = variant.ingestionStorageFactory,
    outboxFactory = variant.outboxFactory,
    configActivatorFactory = () => new AtomicConfigActivator(),
    configHttpFactory,
    configClientFactory = variant.configClientFactory,
    transportFactory,
    historyCoordinatorFactory = (settings: HistoryCoordinatorOptions) => new HistoryAcquisitionCoordinator(settings),
  } = options;
  const signerFactory = options.signerFactory ?? null;
  const resolveBinding = (context: { signal?: AbortSignal }): Binding | Promise<Binding> => (
    options.creatorAccountId && options.authTicket
      ? { creatorAccountId: options.creatorAccountId, installationId: options.installationId,
          authTicket: options.authTicket, storageKey: options.storageKey }
      : chromeAdapter.loadBrainBinding(context)
  );
  const bindingFingerprint = (binding: Binding) => JSON.stringify([binding.installationId, binding.creatorAccountId]);
  return new AgentRuntime({
    registerWakeListeners: (listener) => chromeAdapter.onWake(listener),
    ...(options.onStartupError && { onStartupError: options.onStartupError }),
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
      const rawStorage = ingestionStorageFactory({
        creatorAccountId,
        ...(options.onPendingExpiry && { onPendingExpiry: options.onPendingExpiry }),
        ...(binding.installationId && { installationId: binding.installationId }),
        ...(binding.storageKey && { encryptionKey: binding.storageKey }),
      });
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
      let transport: ReadOnlyAgentWebSocketClient | null = null;
      let history: History | null = null;
      let lazySigner: ReturnType<typeof createLazyAccountSigner> | null = null;
      const configuration = configClientFactory({
        signal,
        identity,
        capabilities: variant.capabilities,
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
          parameterOwner: options.parameterOwner ?? null,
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
          extensionVersion,
          outbox: durableOutbox,
          signer: lazySigner,
          configuration: () => configuration.activeDocument,
          onStateChanged: options.onHistoryStateChanged,
          onPageCommitted: () => {
            return signal.aborted ? undefined : transport?.flushOutbox();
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
        capabilities: variant.helloCapabilities,
        creatorAccountId,
        authTicket,
        reconnectAuthTicket,
        extensionVersion,
        signal,
        ...(chromeAdapter.saveReconnectAuthTicket && {
          persistReconnectAuthTicket: async (ticket, configAuthTicket, controls = { signal, assertCurrent: () => signal.throwIfAborted() }) =>
            chromeAdapter.saveReconnectAuthTicket?.({
              creatorAccountId, authTicket: ticket, configAuthTicket, agentInstallationId,
            }, { ...controls, signal: controls.signal ? AbortSignal.any([signal, controls.signal]) : signal }),
        }),
        persistence: durableOutbox,
        outbox: durableOutbox,
        configClient: configuration,
        health: () => configuration.healthSummary(),
        onSession: () => {
          if (signal.aborted) return;
          history?.syncHistoryPolicy?.();
          void Promise.resolve(lazySigner?.refreshParameters({ force: true })).catch(() => undefined)
            .then(async () => { await history?.wake('admission'); }).catch(() => undefined);
        },
        ...(options.onConfigurationChanged && { onConfigAvailable: options.onConfigurationChanged }),
        onSessionLost: () => { void history?.cancelCurrent?.('Agent session ended'); },
        onIngestAcknowledged: (payload) => {
          if (signal.aborted) return;
          void Promise.resolve(history?.onIngestAcknowledged?.(payload)).catch(() => undefined);
        },
      });
      signal.throwIfAborted();
      return {
        transport, configuration, history,
        async drain() {
          await options.parameterOwner?.suspend();
          await options.parameterOwner?.drain();
          await accountStorage.drain();
        },
        bindingFingerprint: bindingFingerprint(binding),
      };
    },
  });
}
