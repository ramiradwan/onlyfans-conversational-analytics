import { reportBrowserFocus } from '../runtime/browser-focus.mts';
import { affectsSurface } from '../runtime/recovery-backoff.mts';
import {
  UI_SNAPSHOT_MESSAGE_TYPE,
  UI_CLEAR_PREVIEW_MESSAGE_TYPE,
  UI_DELETE_LOCAL_DATA_MESSAGE_TYPE,
  UI_TRANSITION_MESSAGE_TYPE,
  PAIRING_PORT_NAME,
  PAIRING_STATES,
  UI_OPEN_SURFACE_MESSAGE_TYPE,
} from '../contracts/browser.mts';
import { customerReleaseConfig } from '../runtime/customer-release-config.mts';
import { createLatestRefresh } from '../runtime/latest-refresh.mts';
import { isRecord } from '../contracts/values.mts';
import type { LegalActivationController } from '../runtime/legal-activation-controller.mts';
import type { AnalysisReadiness, ConnectionRecovery, PairingView } from '../runtime/customer-journey.mts';
export type { PairingView } from '../runtime/customer-journey.mts';
import { LOCAL_SERVICE_ORIGIN, assertLocalServiceUrl } from '../transport/local-service-endpoints.mts';
import { isReadinessResponse, READINESS_REQUEST, READINESS_RESPONSE } from '../runtime/surface-readiness.mts';
import { projectSupportChannels, type SupportChannels } from './support-channels.mts';

type Snapshot = Awaited<ReturnType<LegalActivationController['surfaceSnapshot']>>;
export interface SurfaceModel {
  status: Snapshot['status'] | null;
  legal: Snapshot['legal'] | null;
  deletionIncomplete: boolean;
  pairing: PairingView;
  desktopRuntimeReachable: boolean;
  connectionRecovery: ConnectionRecovery;
  analysisReadiness: AnalysisReadiness;
  config: { dashboard_url: string; history_settings_url: string; desktop_app_download_url: string; support_channels: SupportChannels };
}
export type SurfaceClient = ReturnType<typeof createSurfaceClient>;

interface PendingRequest {
  port: chrome.runtime.Port;
  timer: number;
}
interface ReadinessRequest extends PendingRequest {
  epoch: string;
  id: string;
}
interface PendingCommand extends PendingRequest {
  command: 'forget';
  resolve: () => void;
  reject: (error: unknown) => void;
}

const unknownReadiness = (): AnalysisReadiness => ({ commercial_authority: 'unknown', analysis_admission: 'blocked' });
export function isFullFamilyStatus(status: SurfaceModel['status']) {
  return status?.consent?.mode === 'full'
    || (status?.consent?.mode === 'paused' && status.consent.resume_mode === 'full');
}
export class NoticeError extends Error {}
export const noticeText = (error: unknown, fallback: string) => error instanceof NoticeError ? error.message : fallback;

export function secureExternalUrl(value: unknown) {
  if (typeof value !== 'string') return null;
  try {
    const url = new URL(value);
    return url.protocol === 'https:' && !url.username && !url.password && !url.hostname.endsWith('.invalid') ? url.href : null;
  } catch { return null; }
}

class DeletionIncomplete extends Error {}
type Reply<T> = { ok: true; result: T; status?: Snapshot['status'] } | { ok: false; code?: string };
async function request<T>(message: unknown): Promise<T> {
  let timer: number | undefined;
  try {
    const response = await Promise.race([
      chrome.runtime.sendMessage<unknown, Reply<T>>(message),
      new Promise<never>((_, reject) => { timer = setTimeout(() => reject(new Error('runtime_timeout')), 12000); }),
    ]);
    if (response?.ok === false && response.code === 'delete_incomplete') throw new DeletionIncomplete(response.code);
    if (response?.ok !== true) throw new Error(typeof response?.code === 'string' ? response.code : 'request_failed');
    if (isRecord(message)) {
      const { status } = response;
      const expected = message.type === UI_DELETE_LOCAL_DATA_MESSAGE_TYPE ? 'off'
        : message.type === UI_TRANSITION_MESSAGE_TYPE && message.mode === 'revoked' ? 'revoked' : null;
      if (expected && (status?.consent?.mode !== expected || status.phase !== expected
        || status.onlyfans_permission !== false || status.history_permission !== false)) throw new Error('removal_unconfirmed');
      // Clearing is verified inside the storage barrier. New counts may already have arrived.
      if (message.type === UI_CLEAR_PREVIEW_MESSAGE_TYPE && !isRecord(status?.preview)) throw new Error('clear_unconfirmed');
    }
    return response.result;
  } finally { clearTimeout(timer); }
}

export function send(message: unknown) {
  return request<unknown>(message);
}

export function openSurface(surface: 'setup' | 'options', section = '') {
  return send({ type: UI_OPEN_SURFACE_MESSAGE_TYPE, surface, section });
}

// Only presentation lives here. Credentials, evidence and capture stay in the worker.
export function createSurfaceClient(onChange: (model: SurfaceModel) => void, onError: (error: unknown) => void) {
  const model: SurfaceModel = {
    status: null, legal: null, deletionIncomplete: false,
    pairing: { state: 'unavailable', comparison_code: null, owns_attempt: false, desktop_attempt: false, desktop_control: false },
    desktopRuntimeReachable: false, connectionRecovery: 'idle',
    analysisReadiness: unknownReadiness(),
    config: { dashboard_url: `${LOCAL_SERVICE_ORIGIN}/`, history_settings_url: `${LOCAL_SERVICE_ORIGIN}/settings`,
      desktop_app_download_url: customerReleaseConfig.desktop_app_download_url, support_channels: {} },
  };
  let port: chrome.runtime.Port | null = null;
  let stopped = false;
  let deleting = false;
  let reconnectTimer: number | undefined;
  let readiness: ReadinessRequest | null = null;
  let reconnectAttempts = 0, wakeAt = 0;
  const reconnectDelays = [200, 500, 1000];
  function reconnect() {
    if (stopped || reconnectTimer !== undefined) return;
    if (reconnectAttempts >= reconnectDelays.length) {
      model.connectionRecovery = 'exhausted';
      emit(); return;
    }
    model.connectionRecovery = 'retrying';
    emit();
    reconnectTimer = setTimeout(() => {
      reconnectTimer = undefined; connectPort(); void refresh();
    }, reconnectDelays[reconnectAttempts++]);
  }
  let pendingCommand: PendingCommand | null = null;
  const emit = () => { if (!stopped) onChange(model); };
  function resetReadiness() {
    if (readiness) clearTimeout(readiness.timer);
    readiness = null;
    model.analysisReadiness = unknownReadiness();
  }
  function readinessEligible() {
    return port && model.status?.consent?.mode === 'full'
      && model.desktopRuntimeReachable && model.pairing.state === 'paired';
  }
  function requestReadiness() {
    if (!port || !model.status || !readinessEligible() || readiness) return;
    const waiting = { port, epoch: model.status.consent.consent_epoch, id: crypto.randomUUID(), timer: 0 };
    waiting.timer = setTimeout(() => {
      if (readiness !== waiting || port !== waiting.port) return;
      losePort(waiting.port, true);
      waiting.port.disconnect();
    }, 12000);
    readiness = waiting;
    try { waiting.port.postMessage({ type: READINESS_REQUEST, request_id: waiting.id }); }
    catch {
      losePort(waiting.port, true);
      waiting.port.disconnect();
    }
  }
  function losePort(connected: chrome.runtime.Port, readinessUnavailable = false) {
    if (port !== connected || stopped) return;
    port = null; latest.invalidate();
    resetReadiness(); cancelPendingCommand();
    if (readinessUnavailable) model.analysisReadiness = { commercial_authority: 'unavailable', analysis_admission: 'blocked' };
    model.pairing = { state: 'unavailable', comparison_code: null, owns_attempt: false, desktop_attempt: false, desktop_control: false };
    model.desktopRuntimeReachable = false;
    // The replacement port can publish pairing before its first status read.
    // It must not restore the previous worker's control decision.
    if (model.status) model.status = { ...model.status, capture_control_owner: 'unknown' };
    reconnect();
  }
  function connectPort() {
    if (stopped || port) return;
    let connected: chrome.runtime.Port;
    try { connected = chrome.runtime.connect({ name: PAIRING_PORT_NAME }); }
    catch { reconnect(); return; }
    port = connected;
    connected.onMessage.addListener((value: unknown) => {
      if (stopped || port !== connected || !isRecord(value)) return;
      if (value?.type === 'pairing_command_result') {
        if (pendingCommand?.port === connected && value.command === pendingCommand.command) {
          const waiting = pendingCommand; pendingCommand = null; clearTimeout(waiting.timer);
          if (value.ok === true) waiting.resolve(); else waiting.reject(new Error('command_failed'));
        }
        return;
      }
      if (value?.type === 'surface_changed') { void refresh(); return; }
      if (value?.type === READINESS_RESPONSE) {
        if (!readiness || readiness.port !== connected || value.request_id !== readiness.id
          || model.status?.consent?.consent_epoch !== readiness.epoch || !readinessEligible()) return;
        resetReadiness();
        model.analysisReadiness = isReadinessResponse(value)
          ? { commercial_authority: value.commercial_authority, analysis_admission: value.analysis_admission }
          : { commercial_authority: 'unavailable', analysis_admission: 'blocked' };
      } else {
        const state = PAIRING_STATES.find(candidate => candidate === value.state);
        if (!state) return;
        reconnectAttempts = 0; model.connectionRecovery = 'idle';
        model.pairing = { state, owns_attempt: value.owns_attempt === true,
          desktop_attempt: value.desktop_attempt === true,
          // True while the desktop app can control this browser over an open session.
          desktop_control: value.desktop_control === true,
          comparison_code: typeof value.comparison_code === 'string' && /^\d{6}$/u.test(value.comparison_code) ? value.comparison_code : null };
        if (value.state !== 'paired') resetReadiness();
        else requestReadiness();
      }
      emit();
    });
    connected.onDisconnect.addListener(() => losePort(connected));
  }

  function post(type: 'pair' | 'cancel' | 'status' | 'forget') {
    if (!port) throw new NoticeError('The extension is not connected.');
    port.postMessage({ type });
  }
  function command(type: 'forget') {
    if (type !== 'forget' || !port || pendingCommand) return Promise.reject(new Error('command_unavailable'));
    const connected = port;
    return new Promise<void>((resolve, reject) => {
      const waiting = { command: type, port: connected, resolve, reject, timer: 0 };
      waiting.timer = setTimeout(() => {
        if (pendingCommand === waiting) pendingCommand = null;
        waiting.port.disconnect();
        reject(new NoticeError('The connection change could not be confirmed.'));
      }, 12000);
      pendingCommand = waiting;
      try { post(type); } catch (error) { clearTimeout(waiting.timer); pendingCommand = null; reject(error instanceof Error ? error : new Error('command_failed')); }
    });
  }
  function cancelPendingCommand() {
    if (!pendingCommand) return;
    clearTimeout(pendingCommand.timer); pendingCommand.reject(new Error('connection_lost')); pendingCommand = null;
  }
  const latest = createLatestRefresh({
    async read() {
      const result = await request<Snapshot>({ type: UI_SNAPSHOT_MESSAGE_TYPE });
      if (!result?.status?.consent || !result.legal) throw new Error('status_unavailable');
      return result;
    },
    publish({ status, legal }) {
      model.deletionIncomplete = false;
      if (status.consent.mode !== 'full' || status.consent.consent_epoch !== model.status?.consent.consent_epoch
        || status.delivery.transport_state !== 'authenticated') resetReadiness();
      model.status = status;
      model.legal = legal;
      model.desktopRuntimeReachable = isFullFamilyStatus(status)
        && status.brain_reachable && status.delivery.transport_state === 'authenticated';
      if (!model.desktopRuntimeReachable) resetReadiness();
      if (port && isFullFamilyStatus(status)) {
        try { post('status'); }
        catch { losePort(port); return; }
      }
      requestReadiness(); emit();
    },
    onError(error) {
      model.deletionIncomplete = error instanceof DeletionIncomplete;
      model.status = null; model.legal = null; model.desktopRuntimeReachable = false;
      resetReadiness(); emit(); onError(error);
    },
  });
  function refresh() {
    return stopped || deleting ? Promise.resolve() : latest.refresh();
  }
  async function deleteLocalData(retry = false) {
    if (deleting || stopped) throw new Error('command_unavailable');
    deleting = true;
    latest.invalidate();
    model.status = null; model.legal = null; model.desktopRuntimeReachable = false;
    resetReadiness();
    try {
      await send({ type: UI_DELETE_LOCAL_DATA_MESSAGE_TYPE, ...(retry && { retry }) });
    } finally { deleting = false; }
  }
  function sync() {
    if (model.connectionRecovery === 'exhausted' && !port) {
      reconnectAttempts = 0;
      model.connectionRecovery = 'retrying';
      emit();
      connectPort();
    }
    return refresh();
  }
  const visible = () => { if (document.visibilityState === 'visible') void refresh(); };
  const wake = (event: Event) => {
    if (event?.type === 'focus') reportBrowserFocus(event);
    if (document.visibilityState !== 'visible' || Date.now() - wakeAt < 1000) return;
    wakeAt = Date.now();
    if (!port && reconnectTimer === undefined) {
      reconnectAttempts = 0; model.connectionRecovery = 'retrying'; emit(); connectPort();
    }
    visible();
  };
  const changed = (changes: object, area: string) => {
    if (affectsSurface(changes, area)) visible();
  };
  async function start() {
    if (stopped) return;
    window.addEventListener('pagehide', stop, { once: true });
    try {
      const value: unknown = await (await fetch(chrome.runtime.getURL('extension-config.json'))).json();
      if (isRecord(value) && value.schema === 'ofca-extension-config/v1'
        && typeof value.dashboard_url === 'string' && typeof value.history_settings_url === 'string') {
        model.config = { ...model.config,
          support_channels: projectSupportChannels(value.support_channels),
          dashboard_url: assertLocalServiceUrl(value.dashboard_url).href,
          history_settings_url: assertLocalServiceUrl(value.history_settings_url).href };
      }
    } catch { /* Keep the pinned same-computer destinations. */ }
    connectPort(); await refresh();
    if (stopped) return;
    document.addEventListener('visibilitychange', wake);
    window.addEventListener('focus', wake);
    chrome.storage.onChanged.addListener(changed);
  }
  function stop() {
    stopped = true; latest.invalidate(); clearTimeout(reconnectTimer); resetReadiness();
    port?.disconnect(); port = null; cancelPendingCommand();
    document.removeEventListener('visibilitychange', wake); window.removeEventListener('focus', wake);
    window.removeEventListener('pagehide', stop);
    chrome.storage.onChanged.removeListener(changed);
  }
  return { model, start, stop, refresh, sync, post, command, deleteLocalData };
}
