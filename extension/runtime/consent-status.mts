import type { CaptureControlOwner } from '../contracts/browser.mts';
import { localHistoryError, startupError, transportState } from '../contracts/delivery.mts';
import type { CaptureState } from '../transport/acquisition-types.mts';
import type { SignedIn } from '../transport/provisioning-identity.mts';
import { fullCaptureMode, type ConsentPhase, type ConsentState } from './consent-state.mts';
import type { ContentAttachment, Scheduler } from './content-attachment.mts';
import type { Runtime } from './consent-runtime.mts';
import type { DocumentObserverCoordinator } from './document-observer.mts';
import type { PreviewSummary } from './preview-metrics.mts';

export interface RuntimeSummary {
  startup_error_code?: string | null;
  history_error_code?: string | null;
  capture_drop_counts?: Record<string, number>;
  transport_state?: string;
  runtime_ready?: boolean;
  socket_open?: boolean;
  pending_entries?: number | null;
  pending_expires_at?: number | null;
  missing_message_count?: number;
  captured_chats?: number;
  captured_messages?: number;
}

interface CaptureView {
  state: ConsentState;
  phase: ConsentPhase;
  observer: Pick<DocumentObserverCoordinator, 'snapshot'>;
  captureScope: { isOpen: boolean };
  runtime: Runtime;
}
interface ConsentView extends CaptureView {
  observer: Pick<DocumentObserverCoordinator, 'snapshot' | 'awaitsAnswer'>;
  attachment: ContentAttachment;
  deletionPending: boolean;
}

export function captureState(view: CaptureView): CaptureState {
  const { tabs, drops, drop_sources } = view.observer.snapshot();
  const counts = { armed: 0, frozen: 0, discarded: 0 };
  let socket = false;
  const activeDocuments = new Set(tabs.map((tab) => tab.id));
  for (const tab of tabs) {
    if (tab.discarded) { counts.discarded++; continue; }
    if (tab.frozen === true) { counts.frozen++; continue; }
    if (tab.status?.active === true && tab.status.mode === 'full') counts.armed++;
    socket ||= tab.status?.active === true && tab.status.forwarding === true && tab.status.ws2_socket_open === true;
  }
  const reason = view.state.mode === 'paused' ? 'paused'
    : view.state.mode === 'off' ? 'capture_off'
    : view.state.mode !== 'full' ? 'consent_needed'
    : view.phase === 'identity' ? 'hook_not_armed'
    : view.phase !== 'full' ? 'storage_locked'
    : view.runtime.configuration?.activeDocument?.history_acquisition?.enabled === false ? 'paused'
    : tabs.length === 0 ? 'no_onlyfans_tab'
    : counts.discarded === tabs.length ? 'tab_discarded'
    : counts.frozen + counts.discarded === tabs.length ? 'tab_frozen'
    : counts.armed === 0 ? 'hook_not_armed'
    : !view.captureScope.isOpen ? 'paused'
    : !socket ? 'page_socket_closed' : 'ok';
  return { observing: reason === 'ok', reason, tabs: counts, page_socket_open: socket,
    runnable: !['paused', 'capture_off', 'consent_needed', 'account_mismatch', 'storage_locked',
      'no_onlyfans_tab', 'tab_discarded', 'tab_frozen'].includes(reason), drops,
    drop_tabs: [...activeDocuments], drop_sources };
}

function currentHistory(view: ConsentView) {
  const { transport, configuration } = view.runtime;
  const session = transport?.session;
  const document = configuration?.activeDocument;
  const history = document?.history_acquisition;
  if (!fullCaptureMode(view.state) || view.attachment.documentReset || view.deletionPending
    || !session || !document || !configuration.configAuthTicket
    || configuration.creatorAccountId !== session.creator_account_id
    || document.creator_account_id !== session.creator_account_id
    || document.config_revision !== configuration.identity.appliedConfigRevision
    || document.config_revision !== configuration.required?.revision
    || !history) return null;
  return history;
}

export function historyChoiceRevision(view: ConsentView) {
  const history = currentHistory(view);
  return history?.enabled && history.authorized_platform_creator_id ? history.consent_revision || null : null;
}

function count(value: number | undefined) {
  return typeof value === 'number' && Number.isSafeInteger(value) ? value : 0;
}

export type AuthorizationStatus = ReturnType<typeof projectAuthorizationStatus>;
export interface ConsentStatus extends AuthorizationStatus {
  preview: PreviewSummary;
  capture_control_owner: CaptureControlOwner;
  revocation_incomplete?: boolean;
}

// The caller waits for all asynchronous reads under the consent queue before
// projecting. Observer and transport fields then refer to one instant.
export function projectAuthorizationStatus(
  view: ConsentView, onlyFansPermission: boolean, historyPermission: boolean,
  signedIn: SignedIn | undefined, brainReachable: boolean, runtime: RuntimeSummary,
) {
  const { tabs: onlyFansTabs, attached, closed, own } = view.observer.snapshot();
  // A loaded page that says nothing can't be read. That isn't a signed-out answer.
  const silent = onlyFansTabs.some(tab => !tab.loading) && ![...signedIn?.tabs.values() ?? []].some(({ says }) => says);
  const account: 'known' | 'waiting' | 'missing' | 'silent' | 'unread' = signedIn?.accountId ? 'known'
    : view.observer.awaitsAnswer ? 'waiting' : !silent ? 'missing' : own ? 'silent' : 'unread';
  return {
    schema: 'ofca-popup-status/v1' as const,
    consent: structuredClone(view.state),
    phase: view.phase,
    reload_required: false,
    observer: { attachment: attached ? 'ready' : view.attachment.scriptMode ? 'checking' : 'blocked', closed, account },
    onlyfans_permission: onlyFansPermission,
    local_service_permission: true,
    history_permission: historyPermission,
    history_choice_revision: historyChoiceRevision(view),
    history_disabled: currentHistory(view)?.enabled === false,
    brain_reachable: brainReachable,
    brain_bound: view.phase === 'full',
    delivery: {
      startup_error_code: startupError(runtime.startup_error_code),
      history_error_code: localHistoryError(runtime.history_error_code),
      browser_tab_sleeping: view.phase === 'full'
        && onlyFansTabs.some((tab) => Number.isInteger(tab?.id))
        && onlyFansTabs.every((tab) => Object.hasOwn(tab, 'frozen') && tab.frozen === true),
      capture_drop_counts: structuredClone(runtime.capture_drop_counts ?? {}),
      transport_state: transportState(runtime.transport_state),
      runtime_ready: runtime.runtime_ready === true,
      socket_open: runtime.socket_open === true,
      pending_entries: runtime.pending_entries == null ? null : count(runtime.pending_entries),
      pending_expires_at: runtime.pending_expires_at ?? null,
      missing_message_count: count(runtime.missing_message_count),
      captured_chats: count(runtime.captured_chats),
      captured_messages: count(runtime.captured_messages),
    },
  };
}

export function requestReport(runtime: Runtime, options?: { periodic: boolean }) {
  const history = runtime.history;
  if (history && 'requestCaptureStateReport' in history) {
    const request = history.requestCaptureStateReport(options);
    void request?.catch(() => undefined);
  }
}

export function captureNotification(runtime: Runtime, scheduler: Scheduler, now: () => Date) {
  let lastReportAt: number | null = null;
  let timer: number | null = null;
  return () => {
    const current = now().getTime();
    const windowMs = 5_000;
    if (lastReportAt === null || current - lastReportAt >= windowMs) {
      lastReportAt = current;
      if (timer !== null) scheduler.clearTimeout(timer);
      timer = null;
      requestReport(runtime);
      return;
    }
    if (timer !== null) return;
    timer = scheduler.setTimeout(() => {
      timer = null;
      lastReportAt = now().getTime();
      requestReport(runtime);
    }, lastReportAt + windowMs - current);
  };
}
