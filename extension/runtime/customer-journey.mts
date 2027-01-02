import type { ConsentStatus } from './consent-status.mts';
import type { PairingState } from '../contracts/browser.mts';
import type { Readiness } from './surface-readiness.mts';

export interface PairingView extends PairingState {
  owns_attempt: boolean;
  desktop_attempt: boolean;
  desktop_control: boolean;
}
export type ConnectionRecovery = 'idle' | 'retrying' | 'exhausted';
export type AnalysisReadiness = Readiness | { commercial_authority: 'unknown'; analysis_admission: 'blocked' };
interface JourneyFacts {
  status: ConsentStatus | null;
  pairing: PairingView;
  desktopRuntimeReachable: boolean;
  desktopDownloadAvailable?: boolean;
  connectionRecovery?: ConnectionRecovery;
  analysisReadiness?: AnalysisReadiness;
  resumeAvailable?: boolean;
  modeChoiceAvailable?: boolean;
  agreementReviewAvailable?: boolean;
}

export type Journey = ReturnType<typeof deriveCustomerJourney>;

export const desktopSetup = {
  needed: { title: 'Desktop app needed', body: 'Full analytics runs in the Windows app on this computer.' },
  unconfirmed: { title: 'Connection not confirmed', body: 'Open the desktop app to finish connecting.' },
  waiting: { title: 'Connecting to the desktop app', body: 'Keep this page open.' },
  failed: { title: 'Connection didn’t finish', body: 'In the desktop app, choose “Connect extension” to try again.' },
  outdated: { title: 'Update the desktop app', body: 'Install the update, then choose “Connect extension” in the app.' },
} as const;

/** Shown while no open page names the account. Only our own loading tab leaves nothing to do. */
export const accountSetup = {
  waiting: { title: 'Opening OnlyFans…', body: '', label: null },
  silent: { title: 'The extension can’t read the OnlyFans tab', body: '', label: 'Open the OnlyFans tab' },
  unread: { title: 'The extension can’t read your open OnlyFans tab', body: '', label: 'Open a new OnlyFans tab' },
  missing: { title: 'The app doesn’t see your OnlyFans account', body: 'Check that you’re signed in to OnlyFans.',
    label: 'Open the OnlyFans tab' },
} as const;

export function missingAccount(status: ConsentStatus | null, anyPhase = false) {
  const account = status && (anyPhase || status.phase === 'identity') ? status.observer.account : 'known';
  return account === 'known' ? null : accountSetup[account];
}

export function asksForAccount(journey: { title: string } | null) {
  return Object.values(accountSetup).some(({ title }) => title === journey?.title);
}

export const CUSTOMER_STATES = Object.freeze({
  ANALYTICS_OFF: 'analytics_off',
  PREVIEW_AVAILABLE: 'preview_available',
  PAUSED: 'paused',
  DESKTOP_APP_NEEDED: 'desktop_app_needed',
  DESKTOP_APP_UNAVAILABLE: 'desktop_app_unavailable',
  DESKTOP_UPDATE_NEEDED: 'desktop_update_needed',
  SETUP_INCOMPLETE: 'setup_incomplete',
  PAIRING_REQUIRED: 'pairing_required',
  PAIRING_IN_PROGRESS: 'pairing_in_progress',
  PAIRING_FAILED: 'pairing_failed',
  PAIRING_NOT_READY: 'pairing_not_ready',
  ACTIVATION_CHECKING: 'activation_checking',
  ACTIVATION_REQUIRED: 'activation_required',
  ACTIVATION_ACTIVE: 'activation_active',
  ACTIVATION_UNAVAILABLE: 'activation_unavailable',
  FULL_READY: 'full_ready',
  FULL_UNAVAILABLE: 'full_unavailable',
});

export function accountJourney(status: ConsentStatus | null, anyPhase?: boolean) {
  const account = missingAccount(status, anyPhase);
  return account && Object.freeze({
    id: CUSTOMER_STATES.SETUP_INCOMPLETE,
    tone: account.label ? 'warning' : 'progress',
    title: account.title,
    body: account.body,
    primaryAction: account.label && 'open_creator_account',
    primaryLabel: account.label,
    secondaryAction: null,
    secondaryLabel: null,
  });
}

export function deriveCustomerJourney({
  status,
  pairing,
  desktopRuntimeReachable,
  desktopDownloadAvailable = false,
  connectionRecovery = 'idle',
  analysisReadiness = { commercial_authority: 'unknown', analysis_admission: 'blocked' },
  resumeAvailable = false,
  modeChoiceAvailable = false,
  agreementReviewAvailable = false,
}: JourneyFacts, { setup = false } = {}) {
  const canReview = modeChoiceAvailable || agreementReviewAvailable;
  if (status?.consent?.mode === 'paused') {
    const reviewAvailable = !resumeAvailable && canReview;
    return Object.freeze({
      id: CUSTOMER_STATES.PAUSED,
      tone: 'info',
      title: status.consent.resume_mode === 'full' ? 'Full analytics is paused' : 'Paused',
      body: resumeAvailable ? '' : 'Review the updated information to resume.',
      primaryAction: resumeAvailable ? 'resume' : reviewAvailable ? 'choose_mode' : null,
      primaryLabel: resumeAvailable ? 'Resume' : reviewAvailable ? 'Review changes' : null,
      secondaryAction: null,
      secondaryLabel: null,
    });
  }

  if (status?.phase === 'revoked' || status?.consent?.mode === 'revoked') {
    return Object.freeze({
      id: CUSTOMER_STATES.ANALYTICS_OFF,
      tone: 'info',
      title: 'Analytics is off',
      body: '',
      primaryAction: canReview ? 'choose_mode' : null,
      primaryLabel: canReview ? 'Choose how to start' : null,
      secondaryAction: null,
      secondaryLabel: null,
    });
  }

  if (status?.phase === 'permission_required') {
    return Object.freeze({
      id: CUSTOMER_STATES.SETUP_INCOMPLETE,
      tone: 'warning',
      title: 'Allow access to onlyfans.com',
      body: status.consent.mode === 'full'
        ? 'Full analytics needs access to read new messages.' : 'Preview needs access to count your messages.',
      primaryAction: ['preview', 'full'].includes(status.consent.mode) ? 'restore_access' : null,
      primaryLabel: ['preview', 'full'].includes(status.consent.mode) ? 'Allow access' : null,
      secondaryAction: null,
      secondaryLabel: null,
    });
  }

  if (status?.consent?.mode === 'preview') {
    return Object.freeze({
      id: CUSTOMER_STATES.PREVIEW_AVAILABLE,
      tone: 'info',
      title: 'Preview',
      body: 'Open your conversations on OnlyFans. Preview counts messages from the last 7 days as they load.',
      primaryAction: 'review_full',
      primaryLabel: 'Set up Full analytics for Windows',
      secondaryAction: null,
      secondaryLabel: null,
    });
  }

  if (status?.consent.mode !== 'full') {
    return Object.freeze({
      id: CUSTOMER_STATES.ANALYTICS_OFF,
      tone: 'info',
      title: setup ? 'Choose analytics mode' : 'Start with Preview',
      body: 'See how many messages you send and receive each day.',
      primaryAction: modeChoiceAvailable ? 'choose_mode' : null,
      primaryLabel: modeChoiceAvailable ? 'Set up Preview' : null,
      secondaryAction: null,
      secondaryLabel: null,
    });
  }

  if (pairing?.state === 'pairing' || pairing?.state === 'compare') {
    const comparing = pairing.state === 'compare' && (!setup || pairing.owns_attempt && pairing.comparison_code);
    return Object.freeze({
      id: CUSTOMER_STATES.PAIRING_IN_PROGRESS,
      tone: 'progress',
      title: comparing ? 'Check this code in the desktop app' : desktopSetup.waiting.title,
      body: comparing
        ? setup ? 'Check that the desktop app shows the same code, then confirm there. Keep this tab open.'
          : 'Check that the desktop app shows the same code, then confirm there.'
        : desktopSetup.waiting.body,
      primaryAction: null,
      primaryLabel: null,
      secondaryAction: 'cancel_pairing',
      secondaryLabel: 'Cancel',
    });
  }

  if (pairing?.state === 'pairing_failed') {
    return Object.freeze({
      id: CUSTOMER_STATES.PAIRING_FAILED,
      tone: 'error',
      title: setup ? desktopSetup.failed.title : 'Connection was not completed',
      body: setup ? desktopSetup.failed.body : 'In the desktop app, choose Connect extension.',
      primaryAction: setup ? 'open_desktop' : 'pair',
      primaryLabel: setup ? 'Open desktop app' : 'Try connection again',
      secondaryAction: null,
      secondaryLabel: null,
    });
  }

  // The app can only connect for a known account.
  const account = pairing.state === 'unavailable' ? null : accountJourney(status);
  if (account) return account;

  if (pairing.state === 'paired' && !desktopRuntimeReachable) {
    const trying = ['authenticating', 'connecting'].includes(status?.delivery?.transport_state) || connectionRecovery === 'retrying';
    return Object.freeze({
      id: CUSTOMER_STATES.DESKTOP_APP_UNAVAILABLE,
      tone: trying ? 'progress' : 'warning',
      title: trying ? desktopSetup.waiting.title : desktopSetup.unconfirmed.title,
      body: trying ? '' : desktopSetup.unconfirmed.body,
      primaryAction: trying ? null : 'open_desktop',
      primaryLabel: trying ? null : 'Open desktop app',
      secondaryAction: null,
      secondaryLabel: null,
    });
  }

  if (pairing?.state === 'unavailable') {
    const trying = connectionRecovery === 'retrying';
    return Object.freeze({
      id: CUSTOMER_STATES.SETUP_INCOMPLETE,
      tone: trying ? 'progress' : 'warning',
      title: trying ? 'Reconnecting to the extension' : 'Can’t check the connection right now.',
      body: '',
      primaryAction: null,
      primaryLabel: null,
      secondaryAction: null,
      secondaryLabel: null,
    });
  }

  if (pairing?.state === 'desktop_update_needed') {
    return Object.freeze({
      id: CUSTOMER_STATES.DESKTOP_UPDATE_NEEDED,
      tone: 'warning',
      ...desktopSetup.outdated,
      primaryAction: desktopDownloadAvailable ? 'install_desktop' : 'open_desktop',
      primaryLabel: desktopDownloadAvailable ? 'Download update' : 'Open desktop app',
      secondaryAction: desktopDownloadAvailable ? 'open_desktop' : null,
      secondaryLabel: desktopDownloadAvailable ? 'Open desktop app' : null,
    });
  }

  if (!desktopRuntimeReachable) {
    return Object.freeze({
      id: CUSTOMER_STATES.DESKTOP_APP_NEEDED,
      tone: 'warning',
      ...(setup ? desktopSetup.needed : {
        title: 'Full analytics runs in the Windows desktop app',
        body: 'Open the desktop app on this computer to continue.',
      }),
      primaryAction: 'open_desktop',
      primaryLabel: 'Open desktop app',
      secondaryAction: desktopDownloadAvailable ? 'install_desktop' : null,
      secondaryLabel: desktopDownloadAvailable ? 'Download for Windows' : null,
    });
  }

  if (pairing?.state === 'desktop_not_ready') {
    return Object.freeze({
      id: CUSTOMER_STATES.PAIRING_NOT_READY,
      tone: 'warning',
      title: 'Continue in the desktop app',
      body: 'In the desktop app, open Settings and choose Connect extension.',
      primaryAction: 'open_desktop_settings',
      primaryLabel: 'Open desktop app settings',
      secondaryAction: 'pair',
      secondaryLabel: 'Connect extension',
    });
  }

  if (pairing.state !== 'paired') {
    return Object.freeze({
      id: CUSTOMER_STATES.PAIRING_REQUIRED,
      tone: 'info',
      title: 'Connect to the desktop app',
      body: 'Connect to view insights from your conversations.',
      primaryAction: 'pair',
      primaryLabel: 'Connect extension',
      secondaryAction: 'open_dashboard',
      secondaryLabel: 'Open desktop app',
    });
  }

  if (status?.delivery?.transport_state !== 'authenticated') {
    const trying = ['authenticating', 'connecting'].includes(status?.delivery?.transport_state) || connectionRecovery === 'retrying';
    return Object.freeze({
      id: CUSTOMER_STATES.FULL_UNAVAILABLE,
      tone: trying ? 'progress' : 'warning',
      title: trying ? desktopSetup.waiting.title : desktopSetup.unconfirmed.title,
      body: trying ? '' : desktopSetup.unconfirmed.body,
      primaryAction: trying ? null : 'open_dashboard',
      primaryLabel: trying ? null : 'Open desktop app',
      secondaryAction: null,
      secondaryLabel: null,
    });
  }

  if (analysisReadiness.commercial_authority === 'unknown') {
    return Object.freeze({
      id: CUSTOMER_STATES.ACTIVATION_CHECKING,
      tone: 'progress',
      title: setup ? 'Checking Full analytics…' : 'Checking activation',
      body: '',
      primaryAction: 'open_dashboard',
      primaryLabel: 'Open desktop app',
      secondaryAction: null,
      secondaryLabel: null,
    });
  }

  if (analysisReadiness.commercial_authority === 'required') {
    return Object.freeze({
      id: CUSTOMER_STATES.ACTIVATION_REQUIRED,
      tone: 'warning',
      title: 'Set up Full analytics',
      body: setup ? 'Continue in the desktop app.' : 'Continue in Settings in the desktop app.',
      primaryAction: 'open_dashboard',
      primaryLabel: 'Open desktop app',
      secondaryAction: null,
      secondaryLabel: null,
    });
  }

  if (analysisReadiness.commercial_authority === 'unavailable') {
    return Object.freeze({
      id: CUSTOMER_STATES.ACTIVATION_UNAVAILABLE,
      tone: 'error',
      title: setup ? 'Can’t check Full analytics right now' : 'Couldn\'t check activation',
      body: '',
      primaryAction: 'open_dashboard',
      primaryLabel: 'Open desktop app',
      secondaryAction: null,
      secondaryLabel: null,
    });
  }

  if (
    analysisReadiness.commercial_authority === 'active'
    && status?.delivery?.browser_tab_sleeping === true
  ) {
    return Object.freeze({
      id: CUSTOMER_STATES.FULL_UNAVAILABLE,
      tone: 'warning',
      title: setup ? 'Updates paused' : 'Open the creator site to continue',
      body: 'Your browser paused the OnlyFans tab. Open it to continue.',
      primaryAction: 'open_creator_account',
      primaryLabel: 'Open the OnlyFans tab',
      secondaryAction: null,
      secondaryLabel: null,
    });
  }

  if (
    analysisReadiness.commercial_authority === 'active'
    && analysisReadiness.analysis_admission === 'admitted'
  ) {
    return Object.freeze({
      id: CUSTOMER_STATES.FULL_READY,
      tone: 'success',
      title: setup ? 'Full analytics is on' : 'Your analysis is ready',
      body: setup ? 'Insights appear in the desktop app.' : '',
      primaryAction: 'open_dashboard',
      primaryLabel: setup ? 'Open desktop app' : 'Open analysis',
      secondaryAction: null,
      secondaryLabel: null,
    });
  }

  if (
    analysisReadiness.commercial_authority === 'active'
    && analysisReadiness.analysis_admission === 'blocked'
  ) {
    return Object.freeze({
      id: CUSTOMER_STATES.ACTIVATION_ACTIVE,
      tone: 'warning',
      title: setup ? 'New messages aren’t being analyzed' : "New messages aren't being analyzed",
      body: '',
      primaryAction: 'open_dashboard',
      primaryLabel: 'Open desktop app',
      secondaryAction: null,
      secondaryLabel: null,
    });
  }

  return Object.freeze({
    id: CUSTOMER_STATES.FULL_UNAVAILABLE,
    tone: 'warning',
    title: setup ? 'Can’t check analysis right now' : 'Analysis status unavailable',
    body: '',
    primaryAction: 'open_dashboard',
    primaryLabel: 'Open desktop app',
    secondaryAction: null,
    secondaryLabel: null,
  });
}
