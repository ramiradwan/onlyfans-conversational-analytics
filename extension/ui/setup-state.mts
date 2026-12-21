import type { ActiveMode } from '../runtime/consent-state.mts';
import type { LegalStatus } from '../runtime/legal-activation-controller.mts';
import type { SurfaceModel } from './surface-client.mts';
import type { SetupWorkspace } from './setup-choice.mts';
import { customerJourney, modeChoiceAvailable, needsAgreement } from './presentation.mts';
import { setupRequirement, type SetupView } from './setup-requirement.mts';

export type ReadyModel = SurfaceModel & {
  status: NonNullable<SurfaceModel['status']>;
  legal: NonNullable<SurfaceModel['legal']>;
};
export function hasSetupStatus(model: SurfaceModel): model is ReadyModel {
  return model.status !== null && model.legal !== null;
}

export const acknowledgments = [
  { id: 'terms-accepted', status: 'terms-recorded', field: 'terms_event_id' },
  { id: 'risk-acknowledged', status: 'risk-recorded', field: 'risk_event_id' },
] as const;

type ReviewField = 'terms_event_id' | 'risk_event_id';
type Validation = { transactionId: string; phase: 'pending' | 'failed' | 'complete' };
export interface ReviewState {
  dismissed: boolean;
  revokedChoice: boolean;
  recording: Partial<Record<ReviewField, string>>;
  validation: Validation | null;
}

export function initialReview(): ReviewState {
  return { dismissed: false, revokedChoice: false, recording: {}, validation: null };
}

export function confirmedChoices(flow: LegalStatus['flow']) {
  return Boolean(flow.terms_event_id && flow.risk_event_id);
}

// An automatic check is issued once per recorded transaction. Only the Retry
// gesture can request another check after an unconfirmed response.
export function beginValidation(previous: Validation | null, flow: LegalStatus['flow'], retry = false): Validation | null {
  if (!confirmedChoices(flow) || flow.stage === 'mode_selection') return null;
  if (previous?.transactionId === flow.transaction_id && (!retry || previous.phase !== 'failed')) return null;
  return { transactionId: flow.transaction_id, phase: 'pending' };
}

export function validationResult(pending: Validation, flow: LegalStatus['flow'] | undefined): Validation {
  const valid = flow?.transaction_id === pending.transactionId && flow.stage === 'mode_selection';
  return { ...pending, phase: valid ? 'complete' : 'failed' };
}

export function setupTask(model: ReadyModel, workspace: SetupWorkspace, review: ReviewState) {
  const { status, legal } = model;
  const { mode, resume_mode: resumeMode } = status.consent;
  const browserTask = workspace.snapshot?.browser_task;
  const agreement = needsAgreement(model);
  const revoked = mode === 'revoked' || status.phase === 'revoked';
  const canChoose = !revoked || review.revokedChoice;
  const fullWorkspace = !revoked && (mode === 'full' || (mode === 'paused' && resumeMode === 'full'));
  const choose = (modeChoiceAvailable(model) && canChoose)
    || (mode === 'preview' && workspace.choice?.mode === 'full')
    || Boolean(browserTask) && !fullWorkspace;
  const reauthorizationMode = legal.requires_reauthorization
    ? resumeMode ?? (mode === 'preview' || mode === 'full' ? mode : null) : null;
  const selected: ActiveMode | null = browserTask ? 'full' : canChoose ? workspace.choice?.mode ?? reauthorizationMode : null;
  const full = selected === 'full' || fullWorkspace;
  const access = status.phase === 'permission_required' && !revoked;
  const reviewMode = selected ?? 'preview';

  let view: SetupView;
  if (full && !browserTask) view = 'desktop';
  else if (!review.dismissed && (choose || selected && agreement)) view = 'consent';
  else if (agreement && (!review.dismissed || mode === 'off')) view = 'start';
  else view = access ? 'access' : 'journey';

  const journey = customerJourney(model, { setup: true });
  const browserAccessReady = Boolean(full && browserTask && view === 'journey');
  const task = browserAccessReady ? 'browser-access-ready' : view === 'journey' ? `journey:${journey.id}`
    : view === 'consent' ? `consent:${reviewMode}` : view;
  const requirement = browserAccessReady ? 'browser-access-ready' : setupRequirement({ model, view, selected, journey });
  const heading = { desktop: 'desktop-entry-title', start: 'start-title', consent: 'activation-title',
    access: 'access-title', journey: 'journey-title' }[view];
  const summary = { desktop: 'Continue in the desktop app', start: 'Choose Preview or Full analytics',
    consent: 'Review data handling and separate choices', access: 'Allow site access',
    journey: full ? 'Browser access' : journey.title }[view];
  const validationFailed = view === 'consent' && legal.flow.stage !== 'mode_selection'
    && review.validation?.transactionId === legal.flow.transaction_id && review.validation.phase === 'failed';
  return { view, task, heading, requirement, summary, reviewMode, journey, fullWorkspace, browserAccessReady,
    validationFailed, previewValue: journey.id === 'preview_available' && view === 'journey' };
}

export type SetupTask = ReturnType<typeof setupTask>;
