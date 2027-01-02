import { exact } from '../../shared/browser-tasks/wire.mts';
import { FOCUS_MESSAGE_TYPE, UI_SNAPSHOT_MESSAGE_TYPE, UI_STATUS_MESSAGE_TYPE, type CaptureControlOwner } from '../contracts/browser.mts';
import { isRecord } from '../contracts/values.mts';
import { isReadiness } from './surface-readiness.mts';
import { createControlDispatch, type ControlCallbacks } from './companion-controls.mts';
import { createCompanionReports, type ReportSources } from './companion-reporting.mts';
import {
  createCompanionAdapters, channelErrorCode, secret, type Connection, type ConnectionOwner,
} from './companion-adapters.mts';
import {
  popupRegistration, ReadinessSuperseded,
  type PairingOwner, type PairingState, type PairOptions, type Subscriber,
} from './companion-popup.mts';
import type { CallControls, CompanionChannel, LoopbackSocket } from '../transport/companion-channel.mts';
import type { accountDatabaseName } from '../transport/read-only-indexeddb-ingestion-storage.mts';
import type { GrantTrust } from '../transport/grant-verifier.mts';
import { openPairingStore, type PairingStore } from './companion-pairing-store.mts';
import { loadPackagedSnow } from './packaged-snow.mts';
import { signAgentSessionProof, snowKeypairGenerator } from './companion-agent-identity.mts';
import { openCompanionChannel, openLoopbackSocket, CompanionChannelError, CompanionOfflineError, safeCompanionCloseReason, safeCompanionChannelDiagnostic } from '../transport/companion-channel.mts';
import { key32, parseMessage } from '../transport/pairing-contract.mts';
import { exchangeChannelKeys, openPairingChannel } from '../transport/pairing-channel.mts';
import { loadGrantTrustSet } from '../transport/grant-verifier.mts';
import { LOCAL_SERVICE_WS, LOCAL_PAIRING_WS } from '../transport/local-service-endpoints.mts';
import {
  createConnectionRecovery, CONNECTION_STABLE_MS, CONNECTION_RECONCILE_ALARM,
} from './recovery-backoff.mts';
import { PARAMETER_ALARM } from './signing-parameters.mts';
import { PROVISIONING_IDENTITY_STORAGE_KEY } from '../transport/provisioning-contexts.mts';
import { PROVISIONING_IDENTITY_MESSAGE_TYPE, PROVISIONING_IDENTITY_RESET_TYPE } from '../capture/envelopes.mts';

export { PAIRING_PORT_NAME, type PairingOwner, type PairingState, type PairOptions } from './companion-popup.mts';

export interface CompanionOptions extends ControlCallbacks, ReportSources {
  chromeApi?: typeof chrome;
  allowsFull: () => boolean;
  hasPermission?: () => Promise<boolean>;
  allowsControl?: () => boolean;
  readinessConsentEpoch?: () => string | null;
  detectedAccountId: () => Promise<string | null>;
  accountDatabaseName: typeof accountDatabaseName;
  storeFactory?: typeof openPairingStore;
  loadSnow?: typeof loadPackagedSnow;
  channelFactory?: typeof openCompanionChannel;
  wireFactory?: typeof openLoopbackSocket;
  now?: () => number;
  random?: () => number;
  scheduler?: Pick<typeof globalThis, 'setTimeout' | 'clearTimeout'>;
  loadTrust?: () => Promise<GrantTrust>;
}
export type CompanionClient = ReturnType<typeof createCompanionClient>;
export const CONNECTION_BLOCKS = Object.freeze(['consent', 'permission', 'account', 'account_changed'] as const);
type Admission = { account: string } | { blocked: typeof CONNECTION_BLOCKS[number] };
type EventRecord = { at: number; event: string };
type ControlSession = { channel: CompanionChannel; controller: AbortController; openedAt: number; pairing: string | null };

const INSTALLATION_KEY = 'agent_installation_id';
const ACTIVE_PARTITION_KEY = 'active_account_partition_v5';
const ANALYSIS_READINESS_SCHEMA = 'ofca-analysis-readiness/v1';
// Refusals before the desktop sends its key: it has no open pairing window, or
// its version predates the pairing channel and cannot read the first frame.
const DESKTOP_REFUSALS = new Map<string | null | undefined, PairingState['state']>([
  ['pairing_state_refused', 'desktop_not_ready'],
  ['pairing_message_invalid', 'desktop_update_needed'],
]);
const failure = () => new CompanionChannelError();
function abortable<T>(operation: Promise<T>, signal: AbortSignal) {
  return new Promise<T>((resolve, reject) => {
    const abort = () => reject(failure());
    signal.addEventListener('abort', abort, { once: true });
    Promise.resolve(operation).then(resolve, reject).finally(() => signal.removeEventListener('abort', abort));
    if (signal.aborted) abort();
  });
}
function validatedAnalysisReadiness(value: unknown) {
  if (!exact(value, ['schema', 'commercial_authority', 'analysis_admission'])
    || value.schema !== ANALYSIS_READINESS_SCHEMA
    || !isReadiness(value)) throw failure();
  return Object.freeze({
    commercial_authority: value.commercial_authority,
    analysis_admission: value.analysis_admission,
  });
}

export function createCompanionClient({
  chromeApi = globalThis.chrome, allowsFull, detectedAccountId, hasPermission,
  // Paused Full and Full awaiting a page can receive desktop controls.
  allowsControl = () => false,
  readinessConsentEpoch = () => null,
  accountDatabaseName,
  storeFactory = openPairingStore, loadSnow = loadPackagedSnow,
  channelFactory = openCompanionChannel, wireFactory = openLoopbackSocket,
  now = Date.now, random = Math.random, scheduler,
  loadTrust = async () => loadGrantTrustSet(await (await fetch(chromeApi.runtime.getURL('companion-grant-trust.json'))).json()),
  ...callbacks
}: CompanionOptions) {
  let storePromise: Promise<PairingStore> | null = null;
  let trustPromise: Promise<GrantTrust> | undefined;
  let installationPromise: Promise<string> | null = null;
  let connecting: Promise<Connection> | null = null, connectingAccount: string | null = null;
  let connectionAbort: AbortController | null = null, active: Connection | null = null;
  let generation = 0, pairingAbort: AbortController | null = null, pairingAccount: string | null = null;
  let state: PairingState = { state: 'unpaired', comparison_code: null };
  const recovery = createConnectionRecovery({ storage: chromeApi.storage.local, now, random });
  const timers = scheduler ?? globalThis;
  const subscribers = new Set<Subscriber>();
  const diagnosticEvents: EventRecord[] = [];
  const record = (event: string, detail: Record<string, unknown> = {}) => {
    diagnosticEvents.push({ at: now(), event, ...detail });
    if (diagnosticEvents.length > 24) diagnosticEvents.shift();
  };
  let pairingOwner: PairingOwner | null = null;
  let offline: 'unpaired' | 'unreachable' | null = null;

  function captureControlOwner(): CaptureControlOwner {
    if (controlReady()) return 'desktop';
    if (controlChannel() || pairingOwner || pairingAbort || connecting || controlOpening) return 'unknown';
    return offline ? 'offline' : 'unknown';
  }

  function pairingKnown(paired: boolean) {
    if (paired && offline !== 'unpaired') return;
    const previous = offline;
    offline = paired ? null : 'unpaired';
    if (previous !== offline) notifySurfaces();
  }

  // Both Full and paused Full use their existing connection attempts. No
  // extra probes, and no inferred ownership from a desktop tab or delivery.
  async function openChannel(options: Parameters<typeof channelFactory>[0], version: number,
    markUnreachable?: Awaited<ReturnType<typeof recovery.reserve>>) {
    if (generation !== version) throw failure();
    if (offline) {
      offline = null;
      notifySurfaces();
    }
    try { return await channelFactory(options); }
    catch (error) {
      if (error instanceof CompanionOfflineError && generation === version && !options.signal?.aborted) {
        offline = 'unreachable';
        await markUnreachable?.(() => generation === version && !options.signal?.aborted);
      }
      throw error;
    }
  }
  const store = () => {
    if (!storePromise) {
      const opening = Promise.resolve().then(() => storeFactory());
      storePromise = opening;
      void opening.catch(() => { if (storePromise === opening) storePromise = null; });
    }
    return storePromise;
  };
  const trust = () => trustPromise ??= loadTrust();
  const installationId = () => installationPromise ??= (async () => {
    const saved = await chromeApi.storage.local.get([INSTALLATION_KEY]);
    const id = saved[INSTALLATION_KEY] ?? crypto.randomUUID();
    if (typeof id !== 'string' || !/^[A-Za-z0-9][A-Za-z0-9._~-]{0,127}$/u.test(id)) throw failure();
    await chromeApi.storage.local.set({ [INSTALLATION_KEY]: id });
    return id;
  })();
  function announce(next: PairingState) { state = next; for (const notify of subscribers) notify({ ...state }); }
  function invalidate() {
    record('invalidate');
    generation++;
    offline = null;
    closeControl();
    pairingAbort?.abort();
    connectionAbort?.abort();
    if (active && active.stableTimer !== null) timers.clearTimeout(active.stableTimer);
    active?.channel.close(); active = null;
    connecting = null;
  }
  // The site has answered. A connection, or an attempt at one, stays only for the account that is signed in.
  function keepFor(accountId: string | null) {
    const own = [active?.accountId, connecting && connectingAccount, pairingAccount];
    if (accountId === null || own.some(account => account && account !== accountId)) invalidate();
  }
  async function admission(expected?: string): Promise<Admission> {
    if (!allowsFull()) return { blocked: 'consent' };
    if (hasPermission && !await hasPermission()) return { blocked: 'permission' };
    const account = await detectedAccountId();
    if (!allowsFull()) return { blocked: 'consent' };
    if (typeof account !== 'string' || !account) return { blocked: 'account' };
    if (expected !== undefined && account !== expected) return { blocked: 'account_changed' };
    return { account };
  }
  async function permitted(expected?: string) {
    const result = await admission(expected);
    if ('blocked' in result) throw failure();
    return result.account;
  }
  // Null waits for an authority change. Zero admits an eligible caller now.
  async function retryAfterMs(expected?: string, failed = false) {
    try {
      const result = await admission(expected);
      if ('blocked' in result) return null;
      if (!failed && active?.accountId === result.account && !active.channel.closed) return 0;
      if (!failed) return await recovery.retryAfterMs();
    } catch { /* An unavailable dependency needs a bounded retry. */ }
    return recovery.afterFailure();
  }
  async function connect(controls: CallControls = {}, requestId?: string, onConnectionStart?: ConnectionOwner, expected?: string) {
    controls.signal?.throwIfAborted(); controls.assertCurrent?.();
    const version = generation;
    const controller = new AbortController();
    const signal = controls.signal ? AbortSignal.any([controller.signal, controls.signal]) : controller.signal;
    const timer = setTimeout(() => controller.abort(), 10_000);
    try {
      const account = await abortable(permitted(expected), signal);
      if (version !== generation) throw failure();
      const connected = await abortable(connectCurrent(account, { ...controls, signal }, requestId, onConnectionStart), signal);
      signal.throwIfAborted(); controls.assertCurrent?.();
      return connected;
    }
    catch (error) {
      record('connect-failed', { reason: safeCompanionCloseReason(channelErrorCode(error)) });
      throw error;
    }
    finally { clearTimeout(timer); }
  }
  async function connectCurrent(
    accountId: string, controls: CallControls & { signal: AbortSignal }, requestId?: string, onConnectionStart?: ConnectionOwner,
  ): Promise<Connection> {
    controls.signal.throwIfAborted(); controls.assertCurrent?.();
    if (active && active.accountId !== accountId) invalidate();
    if (active && !active.channel.closed && active.accountId === accountId) {
      return active;
    }
    if (connecting) {
      if (connectingAccount !== accountId) { invalidate(); throw failure(); }
      const connected = await connecting;
      controls.signal.throwIfAborted(); controls.assertCurrent?.();
      await permitted(accountId);
      return connected;
    }
    const version = generation;
    const controller = new AbortController();
    connectionAbort = controller;
    onConnectionStart?.(controller);
    const timer = setTimeout(() => controller.abort(), 10_000);
    connectingAccount = accountId;
    const current = () => {
      controller.signal.throwIfAborted();
      if (generation !== version || !allowsFull?.()) throw failure();
    };
    const handshakeControls = { signal: controller.signal, assertCurrent: current };
    const operation = (async () => {
      // A late control handshake must finish closing before the Full socket opens.
      if (control && changing(control.channel)) throw failure();
      const pinned = control?.pairing;
      const prior = controlOpening;
      closeControl();
      if (prior) await prior.promise;
      current();
      record('connect-start');
      // The persisted circuit limits automatic reconnects. A freshly confirmed
      // pairing is already a single user-owned, deadline-bounded attempt and
      // must not be rejected by a cooldown earned before a pin existed.
      const markUnreachable = requestId === undefined ? await recovery.reserve() : undefined;
      current();
      const pairingStore = await store();
      const snow = await loadSnow();
      current(); await permitted(accountId);
      const channel = await openChannel({
        url: LOCAL_SERVICE_WS, store: pairingStore, SnowSession: snow.SnowSession,
        accountId, requestId, trust: await trust(), signal: controller.signal,
      }, version, markUnreachable);
      try {
        current(); await permitted(accountId);
        if (channel.identity.creator_account_id !== accountId) throw failure();
        const agentInstallationId = await installationId();
        const authorized = await authenticateChannel(channel, pairingStore, accountId, agentInstallationId, handshakeControls,
          async () => { current(); await permitted(accountId); });
        if (pinned && await pairingStore.savedPairing() !== pinned) throw failure();
        current(); await permitted(accountId);
        const unlocked = await channel.rpc('agent.storage.unseal', { storage_bootstrap: authorized.storage_bootstrap }, handshakeControls);
        if (!exact(unlocked, ['schema', 'creator_account_id', 'credential_kind', 'auth_ticket', 'storage_key_base64'])
          || unlocked.schema !== 'ofca-extension-storage-unlock/v1' || unlocked.creator_account_id !== accountId
          || (unlocked.credential_kind !== 'pairing' && unlocked.credential_kind !== 'reconnect')
          || unlocked.auth_ticket !== authorized.auth_ticket || typeof unlocked.storage_key_base64 !== 'string'
          || !/^[A-Za-z0-9+/]{43}=$/u.test(unlocked.storage_key_base64)
          || atob(unlocked.storage_key_base64).length !== 32
          || btoa(atob(unlocked.storage_key_base64)) !== unlocked.storage_key_base64) throw failure();
        current(); await permitted(accountId);
        active = { channel, accountId, openedAt: now(), stableTimer: null,
          authTicket: authorized.auth_ticket, storageKey: unlocked.storage_key_base64,
          storageBootstrap: authorized.storage_bootstrap, agentInstallationId };
        const admitted = active;
        record('connect-admitted');
        attachControls(channel);
        notifySurfaces();
        void sendSurface();
        scheduleStable(admitted);
        channel.onClose(() => {
          if (active?.channel !== channel) return;
          const wasStable = !active.rotationPending && now() - active.openedAt >= CONNECTION_STABLE_MS;
          const resetOnClose = wasStable && active.stableTimer !== null;
          record('channel-close', { code: channel.closeCode ?? null,
            reason: safeCompanionCloseReason(channel.closeReason), wasStable,
            channel: safeCompanionChannelDiagnostic(channel.closeDiagnostic) });
          if (active.stableTimer !== null) timers.clearTimeout(active.stableTimer);
          active = null;
          notifySurfaces();
          // Queue the reset before any subsequent reserve; a quiet healthy
          // connection need not have been polled by an extension UI.
          if (wasStable) {
            if (resetOnClose) record('circuit-reset');
            void recovery.stable().catch(() => undefined);
          }
        });
        return active;
      } catch { channel.close(); throw failure(); }
    })();
    const bounded = abortable(operation, controller.signal);
    connecting = bounded;
    try { return await bounded; } finally {
      clearTimeout(timer);
      if (connecting === bounded) {
        connecting = null; connectingAccount = null; connectionAbort = null;
        if (offline) notifySurfaces();
      }
    }
  }
  function scheduleStable(bound: Connection) {
    bound.stableTimer = timers.setTimeout(() => {
      bound.stableTimer = null;
      if (active !== bound || bound.channel.closed || bound.rotationPending) return;
      record('circuit-reset');
      void recovery.stable().catch(() => undefined);
    }, CONNECTION_STABLE_MS);
  }
  // Prove the pinned Agent identity to Brain on a newly opened channel.
  async function authenticateChannel(
    channel: CompanionChannel, pairingStore: PairingStore, accountId: string, agentInstallationId: string,
    controls: CallControls, check: () => void | Promise<void>,
  ) {
    const challenge = await channel.rpc('agent.challenge', {}, controls);
    if (!exact(challenge, ['challenge_id', 'challenge', 'session_id', 'expires_at'])
      || typeof challenge.challenge_id !== 'string' || challenge.challenge_id.length > 128
      || typeof challenge.expires_at !== 'string' || challenge.expires_at.length > 40
      || !Number.isFinite(Date.parse(challenge.expires_at))) throw failure();
    const signature = await signAgentSessionProof(await pairingStore.identity(), {
      challenge: challenge.challenge, session_id: challenge.session_id,
    }, channel.identity, agentInstallationId);
    await check();
    const authorized = await channel.rpc('agent.authenticate', { challenge_id: challenge.challenge_id, signature }, controls);
    if (!exact(authorized, ['creator_account_id', 'auth_ticket', 'storage_bootstrap'])
      || authorized.creator_account_id !== accountId || !secret(authorized.auth_ticket)
      || !secret(authorized.storage_bootstrap)) throw failure();
    return { auth_ticket: authorized.auth_ticket, storage_bootstrap: authorized.storage_bootstrap };
  }

  const { attachControls, advertise, applyingControl } = createControlDispatch({
    ...callbacks, allowsFull, allowsControl, controlChannel, notifySurfaces, confirmRevocation,
  });
  const { controlReady, activeAcknowledged, reportSurface, sendSurface } = createCompanionReports({
    ...callbacks, controlChannel, notifySurfaces, advertise,
  });

  // Brain announces a revocation just before committing it. Forget the pin
  // only if Brain then closes this session; a failed revocation keeps both sides paired.
  const revoking = new WeakSet<CompanionChannel>();
  async function confirmRevocation(channel: CompanionChannel) {
    const pinned = channel === control?.channel ? control.pairing : null;
    revoking.add(channel);
    const closed = channel.closed || await new Promise((resolve) => {
      const timer = timers.setTimeout(() => { stop(); resolve(false); }, 3_000);
      const stop = channel.onClose(() => { timers.clearTimeout(timer); stop(); resolve(true); });
    });
    revoking.delete(channel);
    if (!closed || (pinned && await savedPairing() !== pinned)) return;
    await forget(pinned); await revocationListener();
  }
  let revocationListener: () => Promise<unknown> = () => Promise.resolve();
  function controlChannel() {
    if (active && !active.channel.closed) return active.channel;
    if (control && !control.channel.closed) return control.channel;
    return null;
  }
  let control: ControlSession | null = null;
  let controlOpening: { promise: Promise<void>; controller: AbortController } | null = null;
  let controlRetryTimer: number | null = null;
  function closeControl() {
    if (controlRetryTimer !== null) { timers.clearTimeout(controlRetryTimer); controlRetryTimer = null; }
    const wasReady = controlReady();
    const opening = controlOpening; controlOpening = null;
    const current = control; control = null;
    opening?.controller.abort();
    current?.controller.abort(); current?.channel.close();
    if (wasReady && !controlReady()) notifySurfaces();
  }
  function scheduleControl(delay: number) {
    if (controlRetryTimer !== null) return;
    controlRetryTimer = timers.setTimeout(() => { controlRetryTimer = null; void ensureControl(); }, delay);
  }
  const wantsControl = () => allowsControl() && !active && !connecting && !pairingOwner;
  const changing = (channel: CompanionChannel) => revoking.has(channel) || applyingControl(channel);
  async function readingConfirmed() {
    if (active) return !changing(active.channel) && allowsFull() && activeAcknowledged();
    const session = control;
    if (!session || changing(session.channel) || !allowsFull() || !wantsControl() || !activeAcknowledged()) return false;
    const token = await savedPairing();
    if (control !== session || changing(session.channel)) return false;
    if (!token || token !== session.pairing) { closeControl(); return false; }
    return wantsControl() && allowsFull() && activeAcknowledged();
  }
  // Authentication alone grants neither storage access nor an activity transport.
  function ensureControl(focused = false) {
    if (!wantsControl()) { closeControl(); return Promise.resolve(); }
    if (focused && controlRetryTimer !== null) {
      timers.clearTimeout(controlRetryTimer);
      controlRetryTimer = null;
    }
    if (control || controlOpening || controlRetryTimer !== null) return controlOpening?.promise ?? Promise.resolve();
    const version = generation;
    const controller = new AbortController();
    const opening = (async () => {
      const pairingStore = await store();
      if (allowsFull() && (await detectedAccountId() || hasPermission && !await hasPermission())) return;
      const pairing = allowsFull() ? await pairingStore.savedPairing() : null;
      const accountId = await pairingStore.savedAccount();
      if (controller.signal.aborted || generation !== version || !wantsControl()) return;
      pairingKnown(accountId !== null);
      if (accountId === null || (allowsFull() && !pairing)) return;
      const markUnreachable = await recovery.reserve();
      const current = () => { if (controller.signal.aborted || generation !== version || !wantsControl()) throw failure(); };
      current();
      const snow = await loadSnow();
      const channel = await openChannel({ url: LOCAL_SERVICE_WS, store: pairingStore, SnowSession: snow.SnowSession,
        accountId, trust: await trust(), signal: controller.signal }, version, markUnreachable);
      try {
        current();
        if (channel.identity.creator_account_id !== accountId) throw failure();
        const check = async () => {
          current();
          if (allowsFull() && (await pairingStore.savedPairing() !== pairing || await detectedAccountId())) throw failure();
          current();
        };
        await check();
        await authenticateChannel(channel, pairingStore, accountId, await installationId(), { signal: controller.signal }, check);
        await check();
        current();
      } catch { channel.close(); throw failure(); }
      const opened = { channel, controller, openedAt: now(), pairing };
      control = opened;
      record('control-admitted');
      attachControls(channel);
      channel.onClose(() => {
        if (control !== opened) return;
        control = null;
        record('control-close', { code: channel.closeCode ?? null, reason: channel.closeReason ?? null });
        if (now() - opened.openedAt >= CONNECTION_STABLE_MS) void recovery.stable().catch(() => undefined);
        notifySurfaces();
        if (wantsControl()) void recovery.afterFailure().then(scheduleControl);
      });
      notifySurfaces();
      await sendSurface();
    })().catch(async () => {
      controller.abort();
      if (controlOpening?.controller !== controller || !wantsControl() || generation !== version) return;
      const retry = await recovery.afterFailure();
      if (controlOpening?.controller === controller) scheduleControl(retry);
    }).finally(() => {
      if (controlOpening?.controller !== controller) return;
      controlOpening = null;
      if (generation === version && offline === 'unreachable') notifySurfaces();
    });
    controlOpening = { promise: opening, controller };
    return opening;
  }
  async function hasSavedPairing() {
    if (!allowsFull?.()) return false;
    const version = generation;
    const { paired } = await (await store()).status();
    if (version === generation && allowsFull()) pairingKnown(paired);
    return paired === true;
  }
  async function status(): Promise<PairingState> {
    if (!allowsFull()) {
      if (allowsControl() && (await (await store()).status()).paired) return { state: 'paired', comparison_code: null };
      return { state: 'unavailable', comparison_code: null };
    }
    if (await hasSavedPairing()) return { state: 'paired', comparison_code: null };
    if (['pairing', 'compare', 'pairing_failed', 'desktop_not_ready', 'desktop_update_needed'].includes(state.state)) return { ...state };
    let account = null;
    try { account = await detectedAccountId(); } catch {}
    if (typeof account !== 'string' || account.length === 0) {
      return { state: 'setup_incomplete', comparison_code: null };
    }
    return { ...state };
  }
  async function analysisReadiness(controls: CallControls = {}) {
    const epoch = readinessConsentEpoch();
    const connected = await connect(controls);
    const assertCurrent = () => {
      controls.signal?.throwIfAborted(); controls.assertCurrent?.();
      if (!allowsFull() || readinessConsentEpoch() !== epoch || active !== connected || connected.channel.closed) {
        throw new ReadinessSuperseded();
      }
    };
    assertCurrent();
    const reply = await connected.channel.rpc('agent.analysis.readiness', {}, { ...controls, assertCurrent })
      .then(value => ({ value }), (error: unknown) => ({ error }));
    assertCurrent();
    await permitted(connected.accountId).catch(() => { throw new ReadinessSuperseded(); });
    assertCurrent();
    if ('error' in reply) throw reply.error;
    return validatedAnalysisReadiness(reply.value);
  }
  async function pair({ signal }: CallControls = {}) {
    if (pairingAbort !== null) throw failure();
    const controller = new AbortController();
    pairingAbort = controller;
    const combined = signal ? AbortSignal.any([controller.signal, signal]) : controller.signal;
    let expired = false;
    const timer = setTimeout(() => { expired = true; controller.abort(); }, 300_000);
    const wait = <T,>(operation: Promise<T>) => abortable(operation, combined);
    const version = generation;
    let wire: LoopbackSocket | undefined;
    let pending: Awaited<ReturnType<PairingStore['begin']>> | undefined;
    let committed = false, answered = false;
    const check = async (account: string) => {
      combined.throwIfAborted();
      if (generation !== version) throw failure();
      await permitted(account);
    };
    announce({ state: 'pairing', comparison_code: null });
    try {
      const account = pairingAccount = await wait(permitted());
      const pairingStore = await wait(store());
      const snow = await wait(loadSnow());
      await check(account);
      pending = await wait(pairingStore.begin({ agentInstallationId: await wait(installationId()),
        generateNoiseKeypair: snowKeypairGenerator(snow.generateStaticKeypair),
        deadline: Math.floor(Date.now() / 1000) + 300, signal: combined }));
      const { requestId, request } = pending;
      wire = await wait(wireFactory(LOCAL_PAIRING_WS, { signal: combined }));
      const peerKey = await exchangeChannelKeys(wire, key32(request.agent_noise_key));
      answered = true;
      const channel = await openPairingChannel({ wire, SnowSession: snow.SnowSession, peerKey,
        loadPrivateKey: () => pairingStore.channelKey(requestId, { signal: combined }) });
      await channel.send(request);
      const accepted = await wait(pairingStore.acceptOffer(requestId, await channel.receive(), {
        trust: await wait(trust()), detectedAccountId: account, channelPeerKey: peerKey, signal: combined,
      }));
      await check(account);
      await channel.send(accepted.confirm);
      announce({ state: 'compare', comparison_code: accepted.comparisonCode });
      const remaining = Math.max(0, pending.deadline * 1000 - Date.now());
      const result = parseMessage(await channel.receive(remaining), 'pair.result');
      channel.close();
      if (result.pairing_id !== accepted.confirm.pairing_id || result.outcome !== 'confirmed') throw failure();
      await check(account);
      await connect({ signal: combined }, requestId);
      committed = true;
      announce({ state: 'paired', comparison_code: null });
      return { ...state };
    } catch {
      const cancelled = combined.aborted && !expired;
      const refusal = !answered && !combined.aborted ? DESKTOP_REFUSALS.get(wire?.closeReason) : undefined;
      announce({ state: refusal ?? (cancelled ? 'unpaired' : 'pairing_failed'), comparison_code: null });
      throw failure();
    } finally {
      clearTimeout(timer);
      wire?.close();
      if (!committed && pending) await (await store()).cancel();
      if (pairingAbort === controller) pairingAbort = pairingAccount = null;
    }
  }
  async function forget(expectedToken?: string | null) {
    invalidate();
    await (await store()).forget(expectedToken ? { expectedToken } : {});
    pairingKnown(false);
    announce({ state: 'unpaired', comparison_code: null });
  }

  const adapters = createCompanionAdapters({
    active: () => active, connect, allowsFull, record, retryAfterMs, timers, scheduleStable, now,
  });
  const { webSocketFactory, configAdapter, saveReconnectAuthTicket } = adapters;
  function onAccountChange(listener: () => void) {
    const changed = (changes: object, area: string) => {
      if (area === 'session' && Object.hasOwn(changes, PROVISIONING_IDENTITY_STORAGE_KEY)) listener();
    };
    chromeApi.storage.onChanged?.addListener(changed);
    return () => chromeApi.storage.onChanged?.removeListener(changed);
  }
  const adapter = Object.freeze({
    invalidate,
    ensureControl, readingConfirmed,
    onAccountChange,
    bindingRetryAfterMs: (failed: boolean) => retryAfterMs(undefined, failed),
    async retryOnFocus() {
      const version = generation;
      const eligible = () => generation === version && !active && !connecting && !control && !controlOpening
        && !pairingOwner && (allowsFull() || allowsControl());
      if (!eligible() || !(await (await store()).status()).paired) return false;
      return recovery.onFocus(eligible);
    },
    loadAgentInstallationId: installationId,
    async loadAgentIdentity() { return { agentInstallationId: await installationId() }; },
    async loadBrainBinding(controls: CallControls = {}) {
      const bound = await connect(controls);
      controls.signal?.throwIfAborted(); controls.assertCurrent?.();
      const installationId = bound.channel.identity.installation_id;
      await chromeApi.storage.session.set({ [ACTIVE_PARTITION_KEY]: await accountDatabaseName(bound.accountId, installationId) });
      controls.signal?.throwIfAborted(); controls.assertCurrent?.();
      return { creatorAccountId: bound.accountId, installationId, authTicket: bound.authTicket, storageKey: bound.storageKey };
    },
    loadReconnectAuthTicket() { return Promise.resolve(null); },
    saveReconnectAuthTicket,
    async clearBrainBinding() {
      await forget();
      await chromeApi.storage.session.remove([ACTIVE_PARTITION_KEY]);
      (await store()).close(); storePromise = null; installationPromise = null;
    },
    onWake(listener: () => void) {
      const removeAccountListener = onAccountChange(listener);
      // Wait for the stored account. The incoming message precedes validation and persistence.
      const message = (value: unknown) => {
        if (isRecord(value) && (value.type === FOCUS_MESSAGE_TYPE
          || value.type === PROVISIONING_IDENTITY_MESSAGE_TYPE || value.type === PROVISIONING_IDENTITY_RESET_TYPE
          || value.type === UI_SNAPSHOT_MESSAGE_TYPE || value.type === UI_STATUS_MESSAGE_TYPE)) return;
        listener();
      };
      chromeApi.runtime.onMessage.addListener(message);
      const events = [chromeApi.runtime.onStartup, chromeApi.runtime.onInstalled, chromeApi.tabs?.onUpdated].filter(Boolean);
      for (const event of events) event.addListener(listener);
      const alarm = (value: chrome.alarms.Alarm) => { if ([CONNECTION_RECONCILE_ALARM, PARAMETER_ALARM].includes(value?.name)) listener(); };
      chromeApi.alarms?.onAlarm?.addListener(alarm);
      return () => {
        removeAccountListener();
        chromeApi.runtime.onMessage.removeListener(message);
        for (const event of events) event.removeListener?.(listener);
        chromeApi.alarms?.onAlarm?.removeListener?.(alarm);
      };
    },
  });

  // One attempt at a time. Its owner is a setup page port or a desktop port;
  // closing the owner cancels the attempt it started.
  async function savedPairing() { return (await store()).savedPairing(); }
  async function pairFor(owner: PairingOwner, { signal, onPaired = () => Promise.resolve(), replacement = null,
    authorize = () => Promise.resolve(), assertCurrent = () => {} }: PairOptions = {}) {
    if (pairingOwner !== null) return false;
    pairingOwner = owner;
    try {
      const existing = await status();
      if (replacement !== null) {
        const account = await permitted();
        const version = generation;
        await authorize();
        signal?.throwIfAborted();
        await permitted(account);
        if (version !== generation || pairingOwner !== owner) throw failure();
        const pairingStore = await store();
        await pairingStore.forget({ expectedToken: replacement, signal, assertCurrent() {
          assertCurrent();
          if (version !== generation || pairingOwner !== owner || !allowsFull?.()) throw failure();
        } });
        invalidate();
        announce({ state: 'unpaired', comparison_code: null });
        await authorize();
        signal?.throwIfAborted();
      } else if (existing.state === 'paired') {
        if ('desktop' in owner && owner.desktop) throw failure();
        return true;
      }
      await pair({ signal }); await onPaired();
      return true;
    } finally {
      if (pairingOwner === owner) {
        pairingOwner = null;
        if (offline) notifySurfaces();
      }
    }
  }
  function cancelFor(owner: PairingOwner) { if (pairingOwner !== null && pairingOwner === owner) pairingAbort?.abort(); }
  function owns(owner: PairingOwner) { return pairingOwner !== null && pairingOwner === owner; }
  function subscribe(notify: Subscriber) { subscribers.add(notify); return () => { subscribers.delete(notify); }; }
  // Tell every open surface to re-read its state. It carries no state itself.
  function notifySurfaces() { for (const notify of subscribers) notify({ type: 'surface_changed' }); }

  const registerPopup = popupRegistration({
    chromeApi, owns, desktopAttempt: () => pairingOwner !== null && 'desktop' in pairingOwner && pairingOwner.desktop,
    controlReady, readinessConsentEpoch, allowsFull, analysisReadiness, subscribe, pairFor, cancelFor, status,
    forget: async () => {
      if (captureControlOwner() !== 'offline') throw failure();
      await forget();
    },
  });
  return Object.freeze({ adapter, configAdapter, webSocketFactory, invalidate, keepFor, pair, forget, hasSavedPairing, status, analysisReadiness, registerPopup,
    pairFor, savedPairing, cancelFor, owns, subscribe, notifySurfaces, reportSurface, ensureControl, readingConfirmed, controlReady, captureControlOwner,
    onRevoked(listener: () => Promise<unknown>) { revocationListener = listener; },
    get diagnosticEvents() { return diagnosticEvents.map((entry) => ({ ...entry })); },
    get credentialRotation() { return adapters.credentialRotation; },
    get connected() { return active !== null && !active.channel.closed; } });
}
