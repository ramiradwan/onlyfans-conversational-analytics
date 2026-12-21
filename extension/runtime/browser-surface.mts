import { historyError } from '../contracts/delivery.mts';
import { createLatestRefresh } from './latest-refresh.mts';
import type { ConsentStatus } from './consent-status.mts';
import type { ConsentState } from './consent-state.mts';
import type { LegalStatus } from './legal-activation-controller.mts';

interface SurfaceState {
  consent: Pick<ConsentStatus, 'consent' | 'phase' | 'onlyfans_permission' | 'history_permission'>;
  legal: Pick<LegalStatus, 'requires_reauthorization'>;
  historyErrorCode?: string | null;
}

export type BrowserSurface = ReturnType<typeof browserSurface>;
type Destination =
  | { surface: 'setup'; section: 'full'; presentation: 'window' }
  | { surface: 'options'; section: 'history'; presentation: 'window' };

// The extension's own state as reported to Brain over an authenticated
// companion session (ADR 0045). It names no account, count, or identifier.
export const BROWSER_SURFACE_SCHEMA = 'ofca-browser-surface/v2';

export function browserSurface({ consent, legal, historyErrorCode = null }: SurfaceState) {
  const mode = consent?.consent?.mode;
  const capture = mode === 'full' ? 'active'
    : mode === 'paused' && consent.consent.resume_mode === 'full' ? 'paused' : 'off';
  const siteAccess = consent?.phase === 'permission_required' || consent?.onlyfans_permission === false
    ? 'needs_approval'
    : 'granted';
  return {
    schema: BROWSER_SURFACE_SCHEMA,
    capture,
    site_access: siteAccess,
    history_permission: consent?.history_permission === true ? 'granted' : 'missing',
    legal_review_required: legal?.requires_reauthorization === true,
    history_error_code: historyError(historyErrorCode),
  } as const;
}

/** Pause is always accepted; resume goes through the consent controller's Legal checks. */
export function applyControl(consentController: {
  state: Pick<ConsentState, 'mode'>;
  setMode(mode: 'pause' | 'resume'): Promise<unknown>;
}, action: string) {
  if (action === 'capture.pause') {
    return consentController.state?.mode === 'full' ? consentController.setMode('pause') : undefined;
  }
  if (action === 'capture.resume') {
    return consentController.state?.mode === 'paused' ? consentController.setMode('resume') : undefined;
  }
  return undefined;
}

/** Fixed browser destinations only; the page owns any permission prompt. */
export function openBrowserControl(action: string, { openSurface, openCreatorAccount }: {
  openSurface: (request: Destination) => unknown;
  openCreatorAccount: () => unknown;
}) {
  if (action === 'browser.open.creator') return openCreatorAccount();
  if (action === 'browser.open.history') return openSurface({ surface: 'options', section: 'history', presentation: 'window' });
  if (action === 'browser.open.setup' || action === 'browser.open.access') {
    return openSurface({ surface: 'setup', section: 'full', presentation: 'window' });
  }
  throw Error('browser_action_unavailable');
}

// Recompute on change events only. Coalesces bursts into one read.
export function createSurfaceReporter({ companion, readState, relevant = () => true }: {
  companion: {
    reportSurface(surface: BrowserSurface): void;
    ensureControl(): Promise<void>;
    subscribe?(listener: () => void): () => void;
  };
  readState: () => Promise<SurfaceState>;
  relevant?: () => boolean;
}) {
  const ensure = () => { void companion.ensureControl().catch(() => undefined); };
  const latest = createLatestRefresh({
    read: readState,
    publish(state) {
      companion.reportSurface(browserSurface(state));
      ensure();
    },
    onError: ensure,
  });

  function changed() {
    // Preview and off close a paused session without publishing an older read.
    if (!relevant()) {
      latest.invalidate();
      ensure();
      return;
    }
    void latest.refresh().catch(ensure);
  }
  // Session admission is the authoritative opportunity to publish a surface
  // that may have been computed before a companion channel was available.
  companion.subscribe?.(() => changed());
  return Object.freeze({ changed });
}
