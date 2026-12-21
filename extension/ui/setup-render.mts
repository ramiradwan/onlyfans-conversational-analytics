import {
  element, input, show, text, renderLoading, renderJourney, renderReadiness, renderLegalLinks, type PageActions,
} from './dom.mts';
import { secureExternalUrl, type SurfaceModel } from './surface-client.mts';
import {
  hasModeAccess, manualPairingAction, canControlCapture, desktopOwnsCapture, phaseLabel, statusPresentation,
  isPreview, type Journey,
} from './presentation.mts';
import { previewCounts } from './preview-counts.mts';
import type { LaunchState } from './desktop-launch.mts';
import type { SetupWorkspace } from './setup-choice.mts';
import {
  acknowledgments, confirmedChoices, hasSetupStatus,
  type ReadyModel, type ReviewState, type SetupTask,
} from './setup-state.mts';

type Controls = Pick<PageActions, 'lock'>;

function renderModeReview(model: ReadyModel, task: SetupTask, review: ReviewState, page: Controls, pending: boolean) {
  const { legal: { flow }, status } = model;
  const mode = task.reviewMode;
  const ready = confirmedChoices(flow) && flow.stage === 'mode_selection';
  const full = mode === 'full';
  text('activation-title', full ? 'Turn on Full analytics' : 'Turn on Preview');
  show('preview-disclosure', !full);
  show('full-disclosure', full);
  show('enable-preview', !full);
  show('enable-full', full);
  show('not-now-preview', !full);
  show('full-secondary', full);
  show('review-full', !full);
  text('full-secondary', status.consent.mode === 'preview' ? 'Keep Preview' : 'Not now');
  show('mode-permission-note', !hasModeAccess(status, mode));
  show('retry-validation', task.validationFailed);
  page.lock('enable-preview', !ready || pending);
  page.lock('enable-full', !ready || pending);
  for (const { id, field, status: statusId } of acknowledgments) {
    const recorded = Boolean(flow[field]);
    const saving = review.recording[field] === flow.transaction_id;
    const checkbox = input(id);
    checkbox.checked = recorded || saving;
    checkbox.setAttribute('aria-disabled', String(recorded || saving || pending));
    text(statusId, recorded ? 'Recorded' : saving ? 'Saving…' : '');
  }
}

function toneIcon(tone: string, fallback: string) {
  if (tone === 'progress') return 'pending';
  if (tone === 'success') return 'done';
  if (tone === 'error') return 'error';
  if (tone === 'warning') return 'attention';
  return fallback;
}

function renderDesktop(model: ReadyModel, journey: Journey | null, launch: LaunchState,
  workspace: SetupWorkspace, page: Controls) {
  const opening = launch === 'opening';
  const manualAction = workspace.phase === 'standalone' ? manualPairingAction(model) : null;
  const comparison = model.pairing?.state === 'compare' && model.pairing.owns_attempt && model.pairing.comparison_code;
  const compare = journey?.id === 'pairing_in_progress' && typeof comparison === 'string';
  const passiveConnection = journey?.id === 'setup_incomplete' && model.pairing?.state === 'unavailable';
  const launchUnconfirmed = launch === 'unconfirmed' && (!journey || journey.id === 'desktop_app_needed');
  const fullReady = journey?.id === 'full_ready';
  const openOnlyFans = journey?.primaryAction === 'open_creator_account';
  const status = passiveConnection ? '' : opening ? 'Waiting for the desktop app…'
    : launch === 'adopted' && !journey ? 'The desktop app has this browser’s setup request. Continue there.'
      : launchUnconfirmed ? 'Desktop connection not confirmed' : '';
  const tone = journey?.tone ?? 'info';
  const icon = compare ? 'link' : fullReady || journey?.id === 'activation_required' ? 'insights'
    : openOnlyFans ? journey.id === 'full_unavailable' ? 'pause' : 'browser'
      : journey?.id === 'activation_unavailable' || passiveConnection && tone === 'warning' ? 'offline'
        : opening && status && tone === 'progress' ? 'app' : toneIcon(tone, 'app');
  element('desktop-entry').dataset.tone = tone;
  element('desktop-entry').dataset.journeyState = journey?.id ?? 'extension.full_handoff';
  element('desktop-entry').dataset.launchState = launch;
  element('desktop-entry').dataset.composition = compare ? 'decision' : 'guided';
  element('desktop-icon-mark').dataset.icon = icon;
  text('desktop-entry-title', journey?.title ?? 'Full analytics uses the desktop app');
  text('desktop-entry-body', manualAction === 'pair'
    ? 'Open code comparison in desktop settings first.'
    : journey?.body ?? 'Your conversation insights are stored on this computer. Open the desktop app to continue setup.');
  text('desktop-launch-message', status);
  element('desktop-launch-mark').dataset.icon = opening ? 'pending' : launchUnconfirmed ? 'attention' : 'done';
  show('desktop-launch-status', Boolean(status));
  const desktopResources = !passiveConnection && !fullReady && !openOnlyFans && !compare && !model.desktopRuntimeReachable;
  show('desktop-setup-code', desktopResources && !manualAction && !model.pairing?.desktop_control);
  text('desktop-comparison-code', compare ? `${comparison.slice(0, 3)} ${comparison.slice(3)}` : '');
  show('desktop-comparison-code', Boolean(compare));
  const desktopLabel = (fullReady || openOnlyFans) && journey.primaryLabel ? journey.primaryLabel : 'Open desktop app';
  const manualLabels = { pair: 'Compare connection codes', cancel: 'Cancel comparison' };
  element('open-desktop').dataset.action = manualAction ?? (openOnlyFans ? 'open_creator_account' : 'open_desktop');
  text('open-desktop', manualAction ? manualLabels[manualAction] : desktopLabel);
  show('open-desktop', !passiveConnection);
  page.lock('open-desktop', opening || (!manualAction && !openOnlyFans && !workspace.snapshot));
  show('download-desktop', desktopResources && secureExternalUrl(model.config.desktop_app_download_url) !== null);
}

function renderFullStatus(model: ReadyModel, task: SetupTask) {
  const { status, legal } = model;
  const full = status.consent.mode === 'full';
  const controlled = desktopOwnsCapture(model);
  const local = canControlCapture(model);
  const visible = task.fullWorkspace && !task.browserAccessReady && task.view !== 'consent';
  show('full-status', visible);
  if (!visible) return;
  const summary = statusPresentation(model);
  text('full-status-title', summary.label);
  text('full-status-body', summary.body === task.journey.body ? '' : summary.body);
  show('ready-details', full);
  renderReadiness(model);
  text('desktop-status', model.desktopRuntimeReachable || controlled ? 'Connected' : 'Not connected');
  show('desktop-control-note', controlled && full);
  show('pause-full', full && local);
  show('resume-full', !full && local && !legal.requires_reauthorization);
}

const countFormat = new Intl.NumberFormat();
const compactCount = new Intl.NumberFormat('en-US', { notation: 'compact', maximumFractionDigits: 0 });

function renderCount(id: string, value: number) {
  const field = element(id);
  const exact = countFormat.format(value);
  // Keep the entire supported Preview range exact. A larger legacy total can
  // use the shorter display without losing the accessible value.
  const display = value > 9_999_999 ? '10M+' : value > 99_999 ? compactCount.format(value) : exact;
  field.textContent = display;
  field.dataset.wide = String(display.length > 3);
  if (display !== exact) {
    field.title = exact;
    field.setAttribute('aria-label', exact);
  } else {
    field.removeAttribute('title');
    field.removeAttribute('aria-label');
  }
}

function renderPreview(model: ReadyModel, task: SetupTask) {
  const { status } = model;
  const visible = isPreview(status) && task.view === 'journey';
  show('preview-metrics', visible);
  show('preview-summary', visible);
  show('pause', visible && status.consent.mode === 'preview' && canControlCapture(model));
  if (!visible) return;
  const daily = previewCounts(status.preview);
  text('metrics-range', daily.label);
  for (const [id, key] of [['messages-count', 'message_observations'], ['inbound-count', 'inbound_observations'],
    ['outbound-count', 'outbound_observations']] as const) {
    renderCount(id, daily.counts[key] ?? 0);
  }
  for (const [id, key] of [['preview-messages-total', 'message_observations'], ['chats-count', 'chat_observations'],
    ['preview-inbound-total', 'inbound_observations'], ['preview-outbound-total', 'outbound_observations']] as const) {
    renderCount(id, status.preview?.[key] ?? 0);
  }
  show('preview-limit', status.preview?.limited === true);
}

function renderJourneyActions(model: ReadyModel, task: SetupTask) {
  const { status, legal } = model;
  const mode = status.consent.mode;
  const { journey: currentJourney, previewValue, browserAccessReady } = task;
  const icon = ['paused', 'analytics_off'].includes(currentJourney.id) ? 'pause' : toneIcon(currentJourney.tone, 'info');
  element('journey-icon-mark').dataset.icon = icon;
  renderJourney(currentJourney, model);
  const stopped = mode !== 'paused' && status.observer?.helper === 'closed' && status.observer?.attachment !== 'ready';
  const counting = status.observer?.attachment === 'ready' && !status.reload_required;
  element('journey-card').dataset.composition = previewValue ? 'value' : 'guided';
  show('background-tab-note', mode !== 'paused' && status.observer?.helper === 'open');
  show('reopen-background-tab', stopped);
  if (['analytics_off', 'paused'].includes(currentJourney.id)) {
    text('journey-badge', '');
  }
  if (currentJourney.id === 'preview_available') {
    const ready = counting || stopped;
    element('journey-icon-mark').dataset.icon = ready ? 'insights' : 'pending';
    text('journey-title', ready ? currentJourney.title : 'Waiting for messages');
    text('journey-badge', stopped ? 'Updates stopped' : counting ? 'Counting messages' : '');
    text('journey-body', ready ? currentJourney.body : '');
  }
  element('journey-badge').dataset.tone = previewValue && counting ? 'success' : 'neutral';
  for (const [id, action, label] of [['journey-primary', currentJourney.primaryAction,
    currentJourney.primaryAction === 'resume' ? 'Resume' : currentJourney.primaryLabel],
    ['journey-secondary', currentJourney.secondaryAction, currentJourney.secondaryLabel]] as const) {
    element(id).dataset.action = action ?? ''; text(id, label ?? '');
    show(id, Boolean(action) && action !== 'pair' && action !== 'cancel_pairing'
      && (action !== 'resume' || canControlCapture(model)));
  }
  if (browserAccessReady) {
    text('journey-title', 'Browser access is ready'); text('journey-badge', '');
    text('journey-body', 'Continue in the desktop app.'); element('journey-icon-mark').dataset.icon = 'done';
    text('journey-primary', 'Open desktop app'); show('journey-primary', true);
    element('journey-primary').dataset.action = 'open_desktop'; show('journey-secondary', false);
    show('background-tab-note', false); show('reopen-background-tab', false);
  }
  show('review-notice', legal.requires_reauthorization === true);
}

export function renderSetup(model: SurfaceModel, workspace: SetupWorkspace, task: SetupTask | null,
  review: ReviewState, launch: LaunchState, failed: boolean, page: Controls) {
  const main = document.querySelector('main');
  if (!main) throw new Error('Missing setup page');
  const pending = workspace.phase === 'reading' || workspace.phase === 'saving';
  const unavailable = workspace.phase === 'unavailable' && hasSetupStatus(model);
  const loaded = hasSetupStatus(model) && (workspace.phase !== 'reading' || workspace.snapshot !== null) && !unavailable;
  if (loaded || failed || unavailable) main.dataset.presentationReady = 'true';
  for (const id of ['start-choice', 'desktop-entry', 'mode-choice', 'access-card', 'journey-card',
    'legal-unavailable', 'full-status', 'review-notice', 'retry-draft']) show(id, false);
  renderLoading(loaded ? model.status : null, failed || unavailable, model.connectionRecovery, {
    unavailableMessage: unavailable ? 'Your setup could not be loaded.' : model.connectionRecovery === 'exhausted'
      ? 'Open the desktop app for help.' : 'The app can’t connect right now.',
  });
  show('runtime-retry', unavailable);
  text('mode-label', model.status ? phaseLabel(model.status) : statusPresentation(model).label);
  renderLegalLinks(model.legal);
  if (!loaded || !hasSetupStatus(model)) {
    if (failed || unavailable) {
      main.dataset.task = 'unavailable';
      main.dataset.requirement = 'runtime-status';
    } else {
      delete main.dataset.task;
      delete main.dataset.requirement;
    }
    delete main.dataset.ready;
    return;
  }
  main.dataset.ready = 'true';
  if (!task) {
    main.dataset.task = 'legal-unavailable';
    main.dataset.requirement = 'legal-information';
    show('legal-unavailable', true);
    text('step-summary', 'Setup unavailable');
    return;
  }
  const { view, summary, fullWorkspace, journey } = task;
  const { status, legal } = model;
  const mode = status.consent.mode;
  main.dataset.task = task.task;
  main.dataset.requirement = task.requirement;
  main.dataset.step = view;
  const announcement = view === 'desktop' && fullWorkspace ? `${summary}. ${statusPresentation(model).label}.` : summary;
  if (element('step-summary').textContent !== announcement) text('step-summary', announcement);
  show('retry-draft', workspace.issue === 'save');
  show('desktop-entry', view === 'desktop');
  renderDesktop(model, fullWorkspace && !legal.requires_reauthorization ? journey : null, launch, workspace, page);
  show('desktop-back', mode !== 'full' && status.consent.resume_mode !== 'full');
  text('desktop-back', mode === 'preview' ? 'Keep Preview' : 'Back');
  show('mode-choice', view === 'consent');
  if (view === 'consent') renderModeReview(model, task, review, page, pending);
  show('start-choice', view === 'start');
  show('access-card', view === 'access');
  show('journey-card', view === 'journey');
  text('access-title', 'Site access needed');
  text('access-body', 'Allow site access to receive activity from your creator account.');
  element('access-icon-mark').dataset.icon = 'attention';
  show('restore-access', status.phase === 'permission_required');
  renderJourneyActions(model, task);
  renderPreview(model, task);
  renderFullStatus(model, task);
}
