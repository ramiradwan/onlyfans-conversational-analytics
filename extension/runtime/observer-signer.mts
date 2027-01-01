import type { BrowserSigningProvider, ReadResult, HistoryReadResult, ChromeHostOptions, SigningChromeApi } from 'local-authenticated-read-connector/browser-signing';
import type { AcquisitionRead } from '../transport/acquisition-types.mts';
import type { ProviderOptions } from '../transport/agent-runtime-core.mts';
import type { DocumentObserverCoordinator } from './document-observer.mts';
import { SerialExecutor } from './operation-scope.mts';
import { isRecord } from '../contracts/values.mts';
import { ChromeMainWorldSigningHost, createChromeBrowserSigningProvider } from 'local-authenticated-read-connector/browser-signing';

const OBSERVATION_WINDOW_MS = 3_000;

type Preparation = { pendingRevision?: string; signal: AbortSignal; recheckPending: boolean; allowRecovery: boolean };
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
  observationWindowMs = OBSERVATION_WINDOW_MS,
}: {
  observer: DocumentObserverCoordinator;
  createProvider?: (options: Options) => Promise<BrowserSigningProvider>;
  createHost?: (options: ChromeHostOptions) => ChromeMainWorldSigningHost;
  observationWindowMs?: number;
}) {
  // Chrome's overloaded Promise and callback declarations differ from the
  // connector's structural interface. Keep the adaptation at this boundary.
  const asConnectorApi = (api: typeof chrome) => api as unknown as SigningChromeApi;
  const chromeApi = asConnectorApi(options.chromeApi);
  const provider = await createProvider({ ...options, chromeApi, captureTimeoutMs: observationWindowMs });
  const queue = new SerialExecutor();
  let selected: number | null = null;
  const run = <R extends Request, T>(request: R, work: (request: R) => Promise<T>) =>
    queue.run(async () => {
      const signal = request.signal ?? options.signal ?? new AbortController().signal;
      signal.throwIfAborted();
      const tabs = await options.chromeApi.tabs.query({ url: ['https://onlyfans.com/*'] });
      const rank = (tab: chrome.tabs.Tab) => tab.id === selected ? 0 : tab.pinned ? 1 : 2;
      tabs.sort((left, right) => rank(left) - rank(right));
      let failure: unknown = Object.assign(new Error('No runnable page'), { code: 'browser_unavailable' });
      // Try observation on each runnable document before using the single quiet reload.
      for (const tab of tabs) {
        if (tab.id === undefined) continue;
        signal.throwIfAborted();
        provider.captureMode = 'observe-only';
        provider.host = createHost({ chromeApi, tabId: tab.id, captureTimeoutMs: observationWindowMs });
        try {
          const result = await work(request);
          selected = tab.id;
          return result;
        } catch (error) {
          signal.throwIfAborted();
          if (request.refreshMode === 'never' || !isRecord(error)
            || !['browser_unavailable', 'context_lost', 'frozen_tab_unavailable'].includes(String(error.code))) throw error;
          failure = error;
        }
      }
      const pin = tabs.find(tab => tab.pinned && tab.active === false && !tab.pendingUrl);
      if (pin?.id === undefined || request.allowRecovery === false || request.refreshMode === 'never') throw failure;
      // The connector may resolve the exact dependency during observation.
      if ('pendingRevision' in request && request.pendingRevision
        && options.parameterSource?.inspect(request.pendingRevision) !== 'eligible') throw failure;
      await options.persistence.drain();
      signal.throwIfAborted();
      const guarded = new Proxy(options.chromeApi.tabs, {
        get(target, property, receiver): unknown {
          if (property === 'reload') return (id: number) => observer.reloadQuietly(id, signal, (session, current) => options.reserveRecovery(session, current));
          const value: unknown = Reflect.get(target, property, receiver);
          return typeof value === 'function' ? value.bind(target) : value;
        },
      });
      const safe = new Proxy(options.chromeApi, {
        get: (target, key, receiver): unknown => key === 'tabs' ? guarded : Reflect.get(target, key, receiver),
      });
      provider.host = createHost({ chromeApi: asConnectorApi(safe), tabId: pin.id, captureTimeoutMs: 12_000 });
      provider.captureMode = 'safe-reload';
      try {
        const result = await work(request);
        selected = pin.id;
        return result;
      } finally { provider.captureMode = 'observe-only'; }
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
