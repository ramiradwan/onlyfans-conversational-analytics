import type { BrowserSigningProvider, BrowserSigningHost, ReadResult, HistoryReadResult, ChromeHostOptions, OwnedHelperHostOptions, SigningChromeApi } from 'local-authenticated-read-connector/browser-signing';
import type { AcquisitionRead } from '../transport/acquisition-types.mts';
import type { ProviderOptions } from '../transport/agent-runtime-core.mts';
import type { DocumentObserverCoordinator } from './document-observer.mts';
import { SerialExecutor } from './operation-scope.mts';
import { isRecord } from '../contracts/values.mts';
import { ChromeMainWorldSigningHost, createChromeBrowserSigningProvider } from 'local-authenticated-read-connector/browser-signing';

const OBSERVATION_WINDOW_MS = 3_000;

// Keep one provider/store writer while the observer owner serializes helper
// recovery. Each retry opens a new document-bound operation in the connector.
type Preparation = { signal: AbortSignal; recheckPending: boolean; allowRecovery: boolean };
type Request = (AcquisitionRead | Preparation) & { refreshMode?: string; allowRecovery?: boolean };

type Options = Omit<ProviderOptions, 'chromeApi'> & { chromeApi: SigningChromeApi; captureTimeoutMs: number };
function connector(options: Options) {
  if (!options.parameterSource) throw new Error('Verified signing parameter source required');
  return createChromeBrowserSigningProvider({ ...options, parameterSource: options.parameterSource });
}

export async function createObserverSigningProvider(options: ProviderOptions, {
  observer,
  createProvider = connector,
  createHost = (controls) => new ChromeMainWorldSigningHost(controls),
  createHelperHost = (controls) => ChromeMainWorldSigningHost.createForOwnedHelper(controls),
  observationWindowMs = OBSERVATION_WINDOW_MS,
}: {
  observer: DocumentObserverCoordinator;
  createProvider?: (options: Options) => Promise<BrowserSigningProvider>;
  createHost?: (options: ChromeHostOptions) => ChromeMainWorldSigningHost;
  createHelperHost?: (options: OwnedHelperHostOptions) => Promise<ChromeMainWorldSigningHost>;
  observationWindowMs?: number;
}) {
  // Chrome's overloaded Promise and callback declarations differ from the
  // connector's structural interface. Keep the adaptation at this boundary.
  const asConnectorApi = (api: typeof chrome) => api as unknown as SigningChromeApi;
  const chromeApi = asConnectorApi(options.chromeApi);
  const provider = await createProvider({ ...options, chromeApi, captureTimeoutMs: observationWindowMs });
  const existingHost = provider.host;
  let selectedHelper: number | null = null;
  const queue = new SerialExecutor();
  const select = (host: BrowserSigningHost, tabId: number | null) => {
    provider.host = host;
    selectedHelper = tabId;
  };
  const run = <R extends Request, T>(request: R, work: (request: R) => Promise<T>) =>
    queue.run(async () => {
      request.signal?.throwIfAborted();
      if (selectedHelper !== null && observer.helper?.tab_id !== selectedHelper) {
        select(existingHost, null);
      }
      try {
        return await work(request);
      } catch (error) {
        request.signal?.throwIfAborted();
        if (isRecord(error) && error.code === 'context_lost') select(existingHost, null);
        if (request.refreshMode === 'never' || request.allowRecovery === false) throw error;
        if (!isRecord(error) || error.code !== 'browser_unavailable') throw error;
        await options.persistence.drain();
        request.signal?.throwIfAborted();
        return observer.recoverSigning<ChromeMainWorldSigningHost, T>({
          signal: request.signal ?? undefined,
          reserve: (signal) => options.reserveRecovery(signal),
          readExisting: async (tabId, signal) => {
            if (selectedHelper === tabId) throw error;
            select(createHost({ chromeApi, tabId,
              captureTimeoutMs: observationWindowMs }), tabId);
            return work({ ...request, signal });
          },
          createHelper: async ({ helperPagePath, onCreated, trackCreation, signal }) => {
            const tabs = new Proxy(options.chromeApi.tabs, {
              get(target, property, receiver): unknown {
                // The browser may acknowledge a creation after cancellation.
                if (property === 'create') return (options: chrome.tabs.CreateProperties) =>
                  trackCreation(() => target.create(options));
                const value: unknown = Reflect.get(target, property, receiver);
                return typeof value === 'function' ? value.bind(target) : value;
              },
            });
            const tracked = new Proxy(options.chromeApi, {
              get(target, property, receiver): unknown {
                return property === 'tabs' ? tabs : Reflect.get(target, property, receiver);
              },
            });
            return createHelperHost({ chromeApi: asConnectorApi(tracked), helperPagePath, onCreated,
              signal, captureTimeoutMs: 12_000 });
          },
          readHelper: (host, signal) => {
            select(host, host.tabId);
            return work({ ...request, signal });
          },
        });
      }
    });

  return Object.freeze({
    get paused() { return provider.paused; },
    pause: () => provider.pause(),
    resume: () => provider.resume(),
    status: () => provider.status(),
    read: (request: AcquisitionRead) => run(request, (controls): Promise<HistoryReadResult | ReadResult> => {
      // Narrow the connector overload to the response shape of the requested operation.
      if (controls.historyEvidence) return provider.read(controls);
      return provider.read(controls);
    }),
    prepare: (request: Preparation) => run(request, async ({ signal, recheckPending }) => {
      if (recheckPending) { await provider.refresh({ signal }); return; }
      const active = await provider.store.active();
      signal?.throwIfAborted();
      if (active && active.proof_policy_version === 3) {
        if (!provider.host.openOperation) throw new Error('Missing document context');
        const operation = await provider.host.openOperation({ signal });
        await operation.assertContext({ signal });
        if (operation.documentIdentity && operation.documentIdentity === active.summary.activation_document) {
          try { if (options.parameterSource?.matchesGeneration(active)) return; }
          catch (error) {
            // Changed bytes under the same exact published revision require a
            // fresh proof. Withdrawal/expiry never permit another revision here.
            if (!isRecord(error) || error.code !== 'parameters_unavailable'
              || options.parameterSource?.inspect(active.config.source_revision) !== 'eligible') throw error;
          }
        }
      }
      await provider.refresh({ signal });
    }),
  });
}
