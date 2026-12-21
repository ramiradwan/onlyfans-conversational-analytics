import { uiSurface } from './ui-surfaces.mjs';
import { isReadinessRequest, READINESS_RESPONSE, type Readiness, type ReadinessResponse } from './surface-readiness.mts';

export const PAIRING_PORT_NAME = 'ofca.companion.pairing';
export class ReadinessSuperseded extends Error {}

export interface PairingState {
  state: 'unpaired' | 'paired' | 'pairing' | 'compare' | 'pairing_failed' | 'desktop_not_ready' | 'unavailable' | 'setup_incomplete';
  comparison_code: string | null;
}

export type PairingOwner = chrome.runtime.Port | { desktop: boolean };
export interface PairOptions {
  signal?: AbortSignal | undefined;
  onPaired?: () => Promise<unknown>;
  replacement?: string | null;
  authorize?: () => Promise<unknown>;
  assertCurrent?: () => void;
}

export type CompanionEvent = PairingState | { type: 'surface_changed'; state?: never; comparison_code?: never };
export type Subscriber = (event: CompanionEvent) => void;

type Response = CompanionEvent | ReadinessResponse | { type: 'pairing_command_result'; command: 'forget'; ok: boolean };
interface PopupOptions {
  onPaired?: () => Promise<unknown>;
  onForget?: () => Promise<unknown>;
}
interface PopupHost {
  chromeApi: typeof chrome;
  owns: (owner: PairingOwner) => boolean;
  desktopAttempt: () => boolean;
  controlReady: () => boolean;
  readinessConsentEpoch: () => string | null;
  allowsFull: () => boolean;
  analysisReadiness: (options: { signal: AbortSignal }) => Promise<Readiness>;
  subscribe: (listener: Subscriber) => () => void;
  pairFor: (owner: PairingOwner, options: PairOptions) => Promise<boolean>;
  cancelFor: (owner: PairingOwner) => void;
  status: () => Promise<PairingState>;
  forget: () => Promise<void>;
}

export function popupRegistration({
  chromeApi, owns, desktopAttempt, controlReady, readinessConsentEpoch, allowsFull,
  analysisReadiness, subscribe, pairFor, cancelFor, status, forget,
}: PopupHost) {
  function registerPopup({ onPaired = () => Promise.resolve(), onForget = () => Promise.resolve() }: PopupOptions = {}) {
    chromeApi.runtime.onConnect.addListener((port) => {
      const surface = uiSurface(port.sender, chromeApi);
      if (port.name !== PAIRING_PORT_NAME || surface === null) return;
      const controller = new AbortController();
      const notify = (value: Response) => {
        if (controller.signal.aborted) return;
        const projection = 'state' in value && value.state ? {
          ...value,
          comparison_code: surface === 'setup' ? value.comparison_code : null,
          owns_attempt: surface === 'setup' && owns(port),
          desktop_attempt: desktopAttempt(),
          desktop_control: controlReady(),
        } : value;
        try { port.postMessage(projection); } catch {}
      };
      let readinessRead: AbortController | null = null;
      async function readReadiness(requestId: string) {
        readinessRead?.abort();
        const reading = new AbortController();
        readinessRead = reading;
        const signal = AbortSignal.any([controller.signal, reading.signal]);
        const epoch = readinessConsentEpoch();
        const current = () => !signal.aborted && readinessRead === reading
          && readinessConsentEpoch() === epoch && allowsFull();
        const respond = (value: Readiness) => {
          if (current()) notify({ type: READINESS_RESPONSE, request_id: requestId, ...value });
        };
        try { respond(await analysisReadiness({ signal })); }
        catch (error) {
          if (!(error instanceof ReadinessSuperseded)) {
            respond({ commercial_authority: 'unavailable', analysis_admission: 'blocked' });
          }
        } finally {
          if (readinessRead === reading) readinessRead = null;
        }
      }
      const unsubscribe = subscribe(notify);
      port.onDisconnect.addListener(() => { unsubscribe(); controller.abort(); });
      port.onMessage.addListener((message: unknown) => {
        if (isReadinessRequest(message)) { void readReadiness(message.request_id); return; }
        if (!message || typeof message !== 'object' || Object.keys(message).length !== 1
          || !('type' in message) || typeof message.type !== 'string'
          || !['pair', 'status', 'forget', 'cancel'].includes(message.type)) return;
        void (async () => {
          if (message.type === 'pair') {
            if (surface !== 'setup') return;
            if (!await pairFor(port, { signal: controller.signal, onPaired })) { notify(await status()); return; }
          }
          else if (message.type === 'forget') {
            if (surface !== 'options') return;
            await forget(); await onForget();
            notify({ type: 'pairing_command_result', command: 'forget', ok: true });
          }
          else if (message.type === 'cancel') {
            if (surface === 'setup') cancelFor(port);
          }
          notify(await status());
        })().catch(() => {
          if (message.type === 'forget') {
            notify({ type: 'pairing_command_result', command: 'forget', ok: false });
          } else if (message.type === 'pair') {
            void status().then(notify, () => notify({ state: 'pairing_failed', comparison_code: null }));
          } else {
            notify({ state: 'pairing_failed', comparison_code: null });
          }
        });
      });
      void status().then(notify).catch(() => notify({ state: 'unavailable', comparison_code: null }));
    });
  }
  return registerPopup;
}
