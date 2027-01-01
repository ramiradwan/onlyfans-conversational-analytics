import { deriveCustomerJourney } from '../runtime/customer-journey.mts';
import { isFullFamilyStatus, secureExternalUrl, type SurfaceModel } from './surface-client.mts';
import type { ConsentStatus } from '../runtime/consent-status.mts';
export type { Journey } from '../runtime/customer-journey.mts';

export function hasModeAccess(status: ConsentStatus, mode: string) {
  return status.onlyfans_permission === true && (mode === 'preview' || status.local_service_permission === true);
}

export function manualPairingAction({ status, legal, pairing }: SurfaceModel) {
  if (!legal?.configured || legal.requires_reauthorization
    || status?.consent.mode !== 'full' || !hasModeAccess(status, 'full')
    || pairing.desktop_attempt || pairing.desktop_control) return null;
  if (pairing.owns_attempt && ['pairing', 'compare'].includes(pairing.state)) return 'cancel';
  return ['unpaired', 'desktop_not_ready', 'desktop_update_needed', 'pairing_failed'].includes(pairing.state) ? 'pair' : null;
}

export function phaseLabel(status: ConsentStatus) {
  return ({ booting: 'Analytics inactive', off: 'Analytics off', preview: 'Preview on', identity: 'Full setup in progress',
    full: 'Full analytics',
    paused: 'Analytics paused', revoked: 'Analytics is off', permission_required: 'Site access needs approval',
    transitioning: 'Applying your choice…', unavailable: 'Analytics unavailable' })[status.phase] ?? 'Analytics inactive';
}
export function modeChoiceAvailable(model: SurfaceModel) {
  const { legal, status } = model;
  if (!legal?.configured || legal.flow.stage !== 'mode_selection') return false;
  const mode = status?.consent.mode ?? legal.consent_mode;
  return !['preview', 'full'].includes(mode) && !(mode === 'paused' && !legal.requires_reauthorization);
}
export function needsAgreement(model: SurfaceModel) {
  const { legal, status } = model;
  if (!legal?.configured) return false;
  const active = status?.consent.mode === 'preview' || status?.consent.mode === 'full';
  const normalPaused = status?.consent.mode === 'paused' && !legal.requires_reauthorization;
  return ((!active && !normalPaused) || legal.requires_reauthorization)
    && (!legal.flow.terms_event_id || !legal.flow.risk_event_id || legal.flow.stage === 'pre_mode');
}
export function customerJourney(model: SurfaceModel, options: { setup?: boolean } = {}) {
  return deriveCustomerJourney({ status: model.status, pairing: model.pairing,
    desktopRuntimeReachable: model.desktopRuntimeReachable,
    connectionRecovery: model.connectionRecovery,
    desktopDownloadAvailable: secureExternalUrl(model.config.desktop_app_download_url) !== null,
    analysisReadiness: model.analysisReadiness,
    resumeAvailable: model.legal?.configured === true && !model.legal.requires_reauthorization,
    agreementReviewAvailable: options?.setup === true && needsAgreement(model),
    modeChoiceAvailable: modeChoiceAvailable(model) }, options);
}
export function isPreview(status: SurfaceModel['status']) {
  return status?.consent.mode === 'preview' || (status?.consent.mode === 'paused' && status.consent.resume_mode === 'preview');
}
export function desktopOwnsCapture(model: SurfaceModel) {
  return isFullFamilyStatus(model.status) && model.status?.capture_control_owner === 'desktop';
}

export function canControlCapture(model: SurfaceModel) {
  return isPreview(model.status) || (isFullFamilyStatus(model.status)
    && model.connectionRecovery === 'idle' && model.status?.capture_control_owner === 'offline');
}
/** A missing delivery report also defaults to "disconnected". Only a confirmed
 * unpaired state, or a desktop that refused to pair, establishes that there is
 * no connection. */
export function connectionLabel(model: SurfaceModel) {
  const { status, pairing, connectionRecovery, desktopRuntimeReachable } = model;
  if (!status) return 'Checking…';
  if (connectionRecovery === 'retrying') return 'Connecting…';
  if (pairing.state === 'unavailable') return 'Can’t check the connection right now.';
  if (pairing.state === 'compare' || pairing.state === 'pairing') return 'Connecting…';
  if (pairing.state === 'unpaired' || pairing.state === 'desktop_update_needed') return 'Not connected';
  if (pairing.state === 'paired') {
    if (desktopRuntimeReachable && status.delivery?.transport_state === 'authenticated') return 'Connected';
    if (['authenticating', 'connecting'].includes(status.delivery?.transport_state)) return 'Connecting…';
    if (status.consent.mode === 'paused' && desktopOwnsCapture(model)) return 'Connected';
  }
  return 'Connection not confirmed';
}

export function tabClosed(status: ConsentStatus) {
  return status.consent.mode === 'full' && status.observer?.closed === true && status.observer.attachment !== 'ready';
}

export function statusLabel(model: SurfaceModel) {
  const { status, pairing, analysisReadiness } = model;
  if (!status) return 'Checking…';
  if (status.phase === 'revoked' || status.consent.mode === 'revoked') return 'Analytics is off';
  if (status.phase === 'permission_required') return 'Needs access';
  if (status.consent.mode === 'paused') return 'Paused';
  if (status.consent.mode === 'off') return 'Analytics is off';
  if (tabClosed(status)) return 'OnlyFans tab closed';
  if (status.consent.mode === 'preview') return 'Preview';
  if (pairing.state === 'compare' && !pairing.desktop_attempt) return 'Confirm connection';
  const connection = connectionLabel(model);
  if (connection !== 'Connected') return connection;
  if (analysisReadiness.commercial_authority === 'required') return 'Activation needed';
  if (analysisReadiness.commercial_authority === 'unavailable') return 'Needs attention';
  if (analysisReadiness.commercial_authority !== 'active') return 'Checking activation';
  if (status.delivery?.browser_tab_sleeping === true) return 'Browser tab paused';
  if (analysisReadiness.analysis_admission === 'blocked') return 'Not ready';
  if (analysisReadiness.analysis_admission !== 'admitted') return 'Checking analysis';
  return 'Ready';
}
export function readinessLabels(model: SurfaceModel) {
  if (model.status?.consent.mode !== 'full') {
    if (isFullFamilyStatus(model.status)) {
      return { connection: connectionLabel(model), activation: 'Not checked', analysis: 'Paused' };
    }
    return { connection: isPreview(model.status) ? 'Not needed for Preview' : connectionLabel(model),
      activation: 'Not checked', analysis: 'Not in use' };
  }
  const connected = model.desktopRuntimeReachable && model.pairing.state === 'paired'
    && model.status.delivery?.transport_state === 'authenticated';
  return { connection: connectionLabel(model),
    activation: ({ active: 'Active', required: 'Required', unavailable: 'Needs attention', unknown: connected ? 'Checking…' : 'Not checked' })[model.analysisReadiness.commercial_authority] ?? 'Checking…',
    analysis: statusLabel(model) === 'Ready'
      ? 'Ready' : model.analysisReadiness.commercial_authority === 'required' ? 'Waiting for activation' : 'Not ready' };
}
