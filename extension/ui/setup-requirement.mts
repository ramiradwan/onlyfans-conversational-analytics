import type { ActiveMode } from '../runtime/consent-state.mts';
import type { Journey } from './presentation.mts';
import type { SurfaceModel } from './surface-client.mts';
import { asksForAccount } from '../runtime/customer-journey.mts';

export type SetupView = 'desktop' | 'start' | 'consent' | 'access' | 'journey';

export function hasPreviewActivity(status: SurfaceModel['status']) {
  return Boolean(status && (status.preview?.message_observations > 0 || status.preview?.chat_observations > 0));
}

/** Group status changes that describe the same visible setup requirement. */
export function setupRequirement({ model, view, selected, journey }: {
  model: SurfaceModel; view: SetupView; selected: ActiveMode | null; journey: Journey;
}) {
  if (view === 'desktop') return 'desktop-handoff';
  if (view === 'start') return 'start-choice';
  if (view === 'consent') return `consent:${model.legal?.requires_reauthorization ? 'reauthorization' : 'initial'}:${selected ?? 'preview'}`;
  if (view === 'access') return 'site-access';
  const { status, pairing } = model;
  switch (journey.id) {
    case 'desktop_app_needed':
    case 'desktop_update_needed':
    case 'desktop_app_unavailable': return 'desktop-connection';
    case 'setup_incomplete':
      if (status?.phase === 'permission_required') return 'site-access';
      if (asksForAccount(journey)) return 'creator-account';
      return 'extension-connection';
    case 'pairing_required':
    case 'pairing_failed':
    case 'pairing_not_ready': return 'pairing';
    case 'pairing_in_progress': return pairing.state === 'compare' ? 'pairing-comparison' : 'pairing';
    case 'activation_checking':
    case 'activation_required':
    case 'activation_unavailable': return 'activation';
    case 'full_unavailable':
      if (status?.delivery?.transport_state !== 'authenticated') return 'desktop-connection';
      if (status?.delivery?.browser_tab_sleeping) return 'creator-tab';
      return 'analysis';
    case 'activation_active': return 'analysis';
    case 'full_ready': return 'analytics-ready';
    // Opening conversations and reading the first results have different actions.
    // Once results exist, further count changes stay in the same view.
    case 'preview_available': return hasPreviewActivity(status) ? 'preview-results' : 'preview-start';
    case 'paused': return 'paused';
    case 'analytics_off': return 'analytics-off';
  }
}
